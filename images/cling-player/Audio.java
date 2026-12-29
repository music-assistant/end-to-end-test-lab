import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.ShortBuffer;
import java.util.function.Supplier;

/** Fetches and decodes one URI after the other with ffmpeg, into the FIFO at the volume set. */
class Audio {
    private static final int SAMPLE_RATE = 48000;
    private static final int BYTES_PER_SECOND = SAMPLE_RATE * 2 * 2;
    private static final int CHUNK_BYTES = 4096;

    volatile int volume = 100;
    volatile boolean muted;
    private final String fifo;
    private Session session;

    Audio(String fifo) {
        this.fifo = fifo;
    }

    /**
     * Play {@code uri} from {@code position} seconds, in place of what plays now.
     *
     * At its end {@code next} gives the URI to go on with, and {@code ended} runs without one.
     */
    synchronized void start(String uri, double position, Supplier<String> next, Runnable ended) {
        stop();
        session = new Session(uri, position, next, ended);
        session.start();
    }

    synchronized void stop() {
        if (session != null) {
            session.cancel();
            session = null;
        }
    }

    synchronized void pause() {
        if (session != null) {
            session.hold(true);
        }
    }

    synchronized void resume() {
        if (session != null) {
            session.hold(false);
        }
    }

    /** Return how many seconds into the current URI the audio written so far is. */
    synchronized double position() {
        return session == null ? 0 : session.position;
    }

    /** Return whether there is audio left to write, also while paused. */
    synchronized boolean isPlaying() {
        return session != null && !session.finished;
    }

    /** Return the URI {@code from} goes on with, or null without one or once it is replaced. */
    private synchronized String advance(Session from) {
        return session == from ? from.next.get() : null;
    }

    private void scale(byte[] chunk, int length) {
        double gain = muted ? 0 : volume / 100.0;
        if (gain == 1) {
            return;
        }
        ShortBuffer samples =
            ByteBuffer.wrap(chunk, 0, length).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer();
        for (int i = 0; i < samples.limit(); i++) {
            samples.put(i, (short) (samples.get(i) * gain));
        }
    }

    private class Session extends Thread {
        volatile double position;
        volatile boolean finished;
        private final Supplier<String> next;
        private final Runnable ended;
        private String uri;
        private Process decoder;
        private boolean held;
        private boolean cancelled;

        Session(String uri, double position, Supplier<String> next, Runnable ended) {
            this.uri = uri;
            this.position = position;
            this.next = next;
            this.ended = ended;
            setDaemon(true);
        }

        @Override
        public void run() {
            try (OutputStream output = new FileOutputStream(fifo)) {
                while (uri != null && play(output)) {
                    uri = advance(this);
                    position = 0;
                }
            } catch (IOException ex) {
                // a decoder that is stopped mid-read ends here too
                if (!isCancelled()) {
                    ClingPlayer.LOG.warning("playback failed: " + ex);
                }
            }
            if (!isCancelled()) {
                ClingPlayer.LOG.info("nothing left to play");
                finished = true;
                ended.run();
            }
        }

        synchronized void cancel() {
            cancelled = true;
            if (decoder != null) {
                decoder.destroyForcibly();
            }
            notifyAll();
        }

        synchronized void hold(boolean held) {
            this.held = held;
            notifyAll();
        }

        /** Play the URI to its end; return false when it was stopped before that. */
        private boolean play(OutputStream output) throws IOException {
            ClingPlayer.LOG.info("playing " + uri + " from " + position + " s");
            if (!startDecoder()) {
                return false;
            }
            InputStream pcm = decoder.getInputStream();
            byte[] chunk = new byte[CHUNK_BYTES];
            int length;
            while ((length = pcm.readNBytes(chunk, 0, CHUNK_BYTES)) > 0) {
                if (!awaitTurn()) {
                    return false;
                }
                scale(chunk, length);
                output.write(chunk, 0, length);
                position += (double) length / BYTES_PER_SECOND;
            }
            return !isCancelled();
        }

        private synchronized boolean startDecoder() throws IOException {
            if (cancelled) {
                return false;
            }
            decoder = new ProcessBuilder(
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-ss", String.valueOf(position), "-i", uri,
                "-f", "s16le", "-ar", String.valueOf(SAMPLE_RATE), "-ac", "2", "pipe:1")
                .redirectError(ProcessBuilder.Redirect.INHERIT)
                .start();
            return true;
        }

        /** Wait while paused; return false once stopped. */
        private synchronized boolean awaitTurn() {
            try {
                while (held && !cancelled) {
                    wait();
                }
            } catch (InterruptedException ex) {
                return false;
            }
            return !cancelled;
        }

        private synchronized boolean isCancelled() {
            return cancelled;
        }
    }
}
