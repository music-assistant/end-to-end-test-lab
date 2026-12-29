import java.net.URI;
import java.util.UUID;
import java.util.logging.Logger;
import org.fourthline.cling.DefaultUpnpServiceConfiguration;
import org.fourthline.cling.UpnpService;
import org.fourthline.cling.UpnpServiceImpl;
import org.fourthline.cling.binding.annotations.AnnotationLocalServiceBinder;
import org.fourthline.cling.model.DefaultServiceManager;
import org.fourthline.cling.model.ModelUtil;
import org.fourthline.cling.model.meta.DeviceDetails;
import org.fourthline.cling.model.meta.DeviceIdentity;
import org.fourthline.cling.model.meta.LocalDevice;
import org.fourthline.cling.model.meta.LocalService;
import org.fourthline.cling.model.meta.ManufacturerDetails;
import org.fourthline.cling.model.meta.ModelDetails;
import org.fourthline.cling.model.types.ServiceType;
import org.fourthline.cling.model.types.UDADeviceType;
import org.fourthline.cling.model.types.UDN;
import org.fourthline.cling.model.types.UnsignedIntegerFourBytes;
import org.fourthline.cling.model.types.UnsignedIntegerTwoBytes;
import org.fourthline.cling.support.avtransport.impl.AVTransportService;
import org.fourthline.cling.support.avtransport.impl.AVTransportStateMachine;
import org.fourthline.cling.support.avtransport.impl.state.AbstractState;
import org.fourthline.cling.support.avtransport.impl.state.NoMediaPresent;
import org.fourthline.cling.support.avtransport.impl.state.PausedPlay;
import org.fourthline.cling.support.avtransport.impl.state.Playing;
import org.fourthline.cling.support.avtransport.impl.state.Stopped;
import org.fourthline.cling.support.avtransport.lastchange.AVTransportLastChangeParser;
import org.fourthline.cling.support.avtransport.lastchange.AVTransportVariable;
import org.fourthline.cling.support.connectionmanager.ConnectionManagerService;
import org.fourthline.cling.support.lastchange.LastChange;
import org.fourthline.cling.support.lastchange.LastChangeAwareServiceManager;
import org.fourthline.cling.support.model.AVTransport;
import org.fourthline.cling.support.model.Channel;
import org.fourthline.cling.support.model.MediaInfo;
import org.fourthline.cling.support.model.PositionInfo;
import org.fourthline.cling.support.model.ProtocolInfos;
import org.fourthline.cling.support.model.SeekMode;
import org.fourthline.cling.support.model.StorageMedium;
import org.fourthline.cling.support.renderingcontrol.AbstractAudioRenderingControl;
import org.fourthline.cling.support.renderingcontrol.lastchange.ChannelMute;
import org.fourthline.cling.support.renderingcontrol.lastchange.ChannelVolume;
import org.fourthline.cling.support.renderingcontrol.lastchange.RenderingControlLastChangeParser;
import org.fourthline.cling.support.renderingcontrol.lastchange.RenderingControlVariable;
import org.fourthline.cling.transport.spi.StreamClient;
import org.seamless.statemachine.States;
import org.seamless.statemachine.TransitionException;

/**
 * A DLNA renderer on Cling's own AVTransport service: {@code ClingPlayer <name> <uuid> <fifo>}.
 *
 * What it answers and refuses, and the actions it offers per state, are Cling's. Only the parts
 * Cling leaves to the maker of a player are here.
 */
public class ClingPlayer {
    static final Logger LOG = Logger.getLogger("player");
    private static final UnsignedIntegerFourBytes INSTANCE = new UnsignedIntegerFourBytes(0);
    // how often Cling's documentation has a renderer send the changes it collected
    private static final long EVENT_INTERVAL_MS = 500;
    private static final String FORMATS =
        "http-get:*:audio/flac:*,http-get:*:audio/x-flac:*,http-get:*:audio/wav:*,"
            + "http-get:*:audio/x-wav:*,http-get:*:audio/mpeg:*";

    public static void main(String[] args) throws Exception {
        String name = args[0];
        Audio audio = new Audio(args[2]);
        AnnotationLocalServiceBinder binder = new AnnotationLocalServiceBinder();

        LocalService<Transports> transports = binder.read(Transports.class);
        LastChangeAwareServiceManager<Transports> transportManager =
            new LastChangeAwareServiceManager<>(transports, new AVTransportLastChangeParser()) {
                @Override
                protected Transports createServiceInstance() {
                    return new Transports(audio);
                }
            };
        transports.setManager(transportManager);

        LocalService<Volume> volume = binder.read(Volume.class);
        LastChangeAwareServiceManager<Volume> volumeManager =
            new LastChangeAwareServiceManager<>(volume, new RenderingControlLastChangeParser()) {
                @Override
                protected Volume createServiceInstance() {
                    return new Volume(audio);
                }
            };
        volume.setManager(volumeManager);

        LocalService<ConnectionManagerService> connections =
            binder.read(ConnectionManagerService.class);
        connections.setManager(new DefaultServiceManager<>(connections, null) {
            @Override
            protected ConnectionManagerService createServiceInstance() {
                return new ConnectionManagerService(null, new ProtocolInfos(FORMATS));
            }
        });

        LocalDevice device = new LocalDevice(
            new DeviceIdentity(new UDN(UUID.fromString(args[1]))),
            new UDADeviceType("MediaRenderer", 1),
            new DeviceDetails(
                name, new ManufacturerDetails("4th Line"), new ModelDetails("Cling", "Lab player", "2.1.2")),
            new LocalService[] {transports, volume, connections});
        UpnpService upnp = new UpnpServiceImpl(new DefaultUpnpServiceConfiguration() {
            @Override
            public StreamClient<?> createStreamClient() {
                return new EventClient(getSyncProtocolExecutorService());
            }

            @Override
            public ServiceType[] getExclusiveServiceTypes() {
                // look for no other devices on the network
                return null;
            }
        });
        upnp.getRegistry().addDevice(device);
        LOG.info(name + " is up");
        while (true) {
            transportManager.fireLastChange();
            volumeManager.fireLastChange();
            Thread.sleep(EVENT_INTERVAL_MS);
        }
    }

    /** Cling's AVTransport service with the states below. */
    public static class Transports extends AVTransportService<Transport> {
        private final Audio audio;

        public Transports(Audio audio) {
            super(Machine.class, Empty.class, Transport.class);
            this.audio = audio;
        }

        @Override
        protected AVTransport createTransport(UnsignedIntegerFourBytes id, LastChange lastChange) {
            return new Transport(id, lastChange, audio, this::ended);
        }

        private void ended() {
            try {
                ((Machine) findStateMachine(INSTANCE)).ended();
            } catch (TransitionException ex) {
                LOG.fine("stopped while the last track ended");
            } catch (Exception ex) {
                throw new IllegalStateException(ex);
            }
        }
    }

    /** What the player holds: the current and the next media, and where it is in the current one. */
    public static class Transport extends AVTransport {
        final Audio audio;
        private final Runnable ended;
        // where Play starts, set by a seek while stopped
        double startAt;
        private MediaInfo next;

        Transport(UnsignedIntegerFourBytes id, LastChange lastChange, Audio audio, Runnable ended) {
            super(id, lastChange, StorageMedium.NETWORK);
            this.audio = audio;
            this.ended = ended;
        }

        @Override
        public PositionInfo getPositionInfo() {
            MediaInfo media = getMediaInfo();
            String position = ModelUtil.toTimeString((long) audio.position());
            return new PositionInfo(
                1, "00:00:00", media.getCurrentURIMetaData(), media.getCurrentURI(), position,
                position, Integer.MAX_VALUE, Integer.MAX_VALUE);
        }

        void start(double position) {
            startAt = 0;
            audio.start(getMediaInfo().getCurrentURI(), position, this::takeNext, ended);
        }

        /** Take new current media. The next media stays, as it does on gmediarender. */
        void load(URI uri, String metadata) {
            // first, or the track that plays could still go on to the next one and replace this
            audio.stop();
            setCurrent(new MediaInfo(uri.toString(), metadata));
        }

        private void setCurrent(MediaInfo media) {
            startAt = 0;
            setMediaInfo(media);
            URI uri = URI.create(media.getCurrentURI());
            getLastChange().setEventedValue(
                getInstanceId(),
                new AVTransportVariable.AVTransportURI(uri),
                new AVTransportVariable.CurrentTrackURI(uri));
        }

        synchronized void setNext(MediaInfo media) {
            next = media;
        }

        /** Make the next media the current one and return its URI, or null without a next one. */
        synchronized String takeNext() {
            if (next == null) {
                return null;
            }
            setCurrent(next);
            next = null;
            return getMediaInfo().getCurrentURI();
        }
    }

    @States({Empty.class, Halted.class, Running.class, Held.class})
    public interface Machine extends AVTransportStateMachine {
        void ended();
    }

    public static class Empty extends NoMediaPresent<Transport> {
        public Empty(Transport transport) {
            super(transport);
        }

        @Override
        public Class<? extends AbstractState> setTransportURI(URI uri, String metadata) {
            getTransport().load(uri, metadata);
            return Halted.class;
        }
    }

    public static class Halted extends Stopped<Transport> {
        public Halted(Transport transport) {
            super(transport);
        }

        @Override
        public void onEntry() {
            super.onEntry();
            getTransport().audio.stop();
        }

        @Override
        public Class<? extends AbstractState<?>> setTransportURI(URI uri, String metadata) {
            getTransport().load(uri, metadata);
            return Halted.class;
        }

        public Class<? extends AbstractState<?>> setNextTransportURI(URI uri, String metadata) {
            getTransport().setNext(new MediaInfo(uri.toString(), metadata));
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> stop() {
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> play(String speed) {
            getTransport().start(getTransport().startAt);
            return Running.class;
        }

        @Override
        public Class<? extends AbstractState<?>> next() {
            getTransport().takeNext();
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> previous() {
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> seek(SeekMode unit, String target) {
            getTransport().startAt = ModelUtil.fromTimeString(target);
            return null;
        }
    }

    public static class Running extends Playing<Transport> {
        public Running(Transport transport) {
            super(transport);
        }

        @Override
        public Class<? extends AbstractState<?>> setTransportURI(URI uri, String metadata) {
            getTransport().load(uri, metadata);
            return Halted.class;
        }

        public Class<? extends AbstractState<?>> setNextTransportURI(URI uri, String metadata) {
            getTransport().setNext(new MediaInfo(uri.toString(), metadata));
            return null;
        }

        public Class<? extends AbstractState<?>> ended() {
            // another track may have started since this one ended
            return getTransport().audio.isPlaying() ? null : Halted.class;
        }

        @Override
        public Class<? extends AbstractState<?>> stop() {
            return Halted.class;
        }

        @Override
        public Class<? extends AbstractState<?>> play(String speed) {
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> pause() {
            getTransport().audio.pause();
            return Held.class;
        }

        @Override
        public Class<? extends AbstractState<?>> next() {
            if (getTransport().takeNext() != null) {
                getTransport().start(0);
            }
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> previous() {
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> seek(SeekMode unit, String target) {
            getTransport().start(ModelUtil.fromTimeString(target));
            return null;
        }
    }

    public static class Held extends PausedPlay<Transport> {
        public Held(Transport transport) {
            super(transport);
        }

        @Override
        public Class<? extends AbstractState<?>> setTransportURI(URI uri, String metadata) {
            getTransport().load(uri, metadata);
            return Halted.class;
        }

        public Class<? extends AbstractState<?>> setNextTransportURI(URI uri, String metadata) {
            getTransport().setNext(new MediaInfo(uri.toString(), metadata));
            return null;
        }

        @Override
        public Class<? extends AbstractState<?>> stop() {
            return Halted.class;
        }

        @Override
        public Class<? extends AbstractState<?>> play(String speed) {
            // the last track may have ended just as it was paused
            if (!getTransport().audio.isPlaying()) {
                return Halted.class;
            }
            getTransport().audio.resume();
            return Running.class;
        }
    }

    /** The volume and mute of the one channel pair. */
    public static class Volume extends AbstractAudioRenderingControl {
        private final Audio audio;

        public Volume(Audio audio) {
            this.audio = audio;
        }

        @Override
        public boolean getMute(UnsignedIntegerFourBytes id, String channel) {
            return audio.muted;
        }

        @Override
        public void setMute(UnsignedIntegerFourBytes id, String channel, boolean muted) {
            audio.muted = muted;
            getLastChange().setEventedValue(
                id, new RenderingControlVariable.Mute(new ChannelMute(Channel.Master, muted)));
        }

        @Override
        public UnsignedIntegerTwoBytes getVolume(UnsignedIntegerFourBytes id, String channel) {
            return new UnsignedIntegerTwoBytes(audio.volume);
        }

        @Override
        public void setVolume(
            UnsignedIntegerFourBytes id, String channel, UnsignedIntegerTwoBytes volume) {
            audio.volume = volume.getValue().intValue();
            getLastChange().setEventedValue(
                id,
                new RenderingControlVariable.Volume(new ChannelVolume(Channel.Master, audio.volume)));
        }

        @Override
        protected Channel[] getCurrentChannels() {
            return new Channel[] {Channel.Master};
        }

        @Override
        public UnsignedIntegerFourBytes[] getCurrentInstanceIds() {
            return new UnsignedIntegerFourBytes[] {INSTANCE};
        }
    }
}
