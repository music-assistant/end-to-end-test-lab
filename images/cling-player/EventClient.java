import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutorService;
import org.fourthline.cling.model.message.StreamRequestMessage;
import org.fourthline.cling.model.message.StreamResponseMessage;
import org.fourthline.cling.model.message.UpnpResponse;
import org.fourthline.cling.transport.impl.StreamClientConfigurationImpl;
import org.fourthline.cling.transport.spi.AbstractStreamClient;

/** Sends the renderer's events. Cling's own client fails to start on a current Java. */
class EventClient extends AbstractStreamClient<StreamClientConfigurationImpl, HttpRequest> {
    // the JDK sets these itself and refuses a request that brings them
    private static final Set<String> SET_BY_JDK =
        Set.of("connection", "content-length", "expect", "host", "upgrade");
    private final StreamClientConfigurationImpl configuration;
    private final HttpClient http =
        HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();

    EventClient(ExecutorService executor) {
        configuration = new StreamClientConfigurationImpl(executor);
    }

    @Override
    public StreamClientConfigurationImpl getConfiguration() {
        return configuration;
    }

    @Override
    public void stop() {}

    @Override
    protected HttpRequest createRequest(StreamRequestMessage message) {
        HttpRequest.Builder request = HttpRequest.newBuilder(URI.create(message.getUri().toString()))
            .timeout(Duration.ofSeconds(configuration.getTimeoutSeconds()));
        for (Map.Entry<String, List<String>> header : message.getHeaders().entrySet()) {
            if (!SET_BY_JDK.contains(header.getKey().toLowerCase())) {
                header.getValue().forEach(value -> request.header(header.getKey(), value));
            }
        }
        HttpRequest.BodyPublisher body = message.hasBody()
            ? HttpRequest.BodyPublishers.ofString(message.getBodyString())
            : HttpRequest.BodyPublishers.noBody();
        return request.method(message.getOperation().getHttpMethodName(), body).build();
    }

    @Override
    protected Callable<StreamResponseMessage> createCallable(
        StreamRequestMessage message, HttpRequest request) {
        return () -> {
            int status = http.send(request, HttpResponse.BodyHandlers.discarding()).statusCode();
            return new StreamResponseMessage(new UpnpResponse(status, ""));
        };
    }

    @Override
    protected void abort(HttpRequest request) {}

    @Override
    protected boolean logExecutionException(Throwable error) {
        return false;
    }
}
