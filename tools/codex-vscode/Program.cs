using System.Buffers;
using System.Diagnostics;
using System.Net.Sockets;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;

// Explicit executable override for a VS Code profile. Each bridged window owns
// its native App Server. Codex routes Telegent and IDE requests independently.
internal static class Program
{
    private const int MessageLimit = 64 * 1024 * 1024;
    private static readonly UTF8Encoding Utf8 = new(false, true);

    private static async Task<int> Main(string[] args)
    {
        try
        {
            var file = Path.Combine(AppContext.BaseDirectory, "telegent-bridge.json");
            using var config = JsonDocument.Parse(await File.ReadAllBytesAsync(file));
            var cli = NativeCli(config.RootElement);
            if (!Path.IsPathFullyQualified(cli) || !File.Exists(cli) ||
                string.Equals(Path.GetFullPath(cli), Environment.ProcessPath, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("Configure the absolute path to the native Codex CLI.");

            var start = new ProcessStartInfo(cli) { UseShellExecute = false };
            foreach (var arg in args) start.ArgumentList.Add(arg);
            if (!IsIdeServer(args))
            {
                using var native = Process.Start(start)!;
                await native.WaitForExitAsync();
                return native.ExitCode;
            }

            var directory = config.RootElement.GetProperty("codex_vscode_bridge_dir").GetString() ?? "";
            if (!Path.IsPathFullyQualified(directory) || new Uri(Path.GetFullPath(directory)).IsUnc ||
                !Directory.Exists(directory))
                throw new InvalidDataException("Configure an existing private local socket directory.");
            // Each launch preserves the IDE's own arguments and owns one unique
            // socket. Other windows can use different workspaces and settings.
            var prefix = Path.Combine(directory, "tg-" + Guid.NewGuid().ToString("N")[..16]);
            var socket = prefix + ".sock";
            if (Utf8.GetByteCount(socket) > 103)
                throw new InvalidDataException("Choose a shorter private socket directory.");
            start.ArgumentList.Add("--listen");
            start.ArgumentList.Add("unix://" + socket.Replace('\\', '/'));
            // The IDE owns stdout. Native startup diagnostics go to stderr.
            start.RedirectStandardOutput = true;
            start.RedirectStandardInput = true;
            using var lifetime = OperatingSystem.IsWindows() ? new ChildLifetime() : null;
            using var server = Process.Start(start)!;
            var drain = server.StandardOutput.BaseStream.CopyToAsync(Stream.Null);
            try
            {
                lifetime?.Add(server);
                using var http = new HttpMessageInvoker(new SocketsHttpHandler {
                    UseProxy = false,
                    ConnectCallback = async (_, cancel) => {
                        var stream = new Socket(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
                        try
                        {
                            await stream.ConnectAsync(new UnixDomainSocketEndPoint(socket), cancel);
                            return new NetworkStream(stream, ownsSocket: true);
                        }
                        catch { stream.Dispose(); throw; }
                    }
                });
                using var wire = await Connect(server, http);
                // Discovery needs only the filename. Windows removes the marker
                // even if the IDE terminates the bridge without closing stdin.
                using var registered = new FileStream(prefix + ".ready", FileMode.CreateNew,
                    FileAccess.Write, FileShare.Read | FileShare.Delete, 1, FileOptions.DeleteOnClose);
                var uplink = ToCodex(Console.OpenStandardInput(), wire);
                var downlink = ToIde(wire, Console.OpenStandardOutput());
                var done = await Task.WhenAny(uplink, downlink, server.WaitForExitAsync());
                await done;
                return server.HasExited ? server.ExitCode : 0;
            }
            finally
            {
                if (!server.HasExited) { server.Kill(entireProcessTree: true); }
                await server.WaitForExitAsync();
                await drain;
                File.Delete(socket);
            }
        }
        catch (Exception error)
        {
            // Never print protocol messages or credentials.
            var message = error is InvalidDataException ? error.Message : error.GetType().Name;
            Console.Error.WriteLine("Telegent Codex bridge: " + message);
            return 1;
        }
    }

    private static string NativeCli(JsonElement config)
    {
        var fallback = config.GetProperty("codex_app_server_cli").GetString() ?? "";
        if (!config.TryGetProperty("codex_vscode_extensions_dir", out var value)) return fallback;
        var root = value.GetString() ?? "";
        var registry = Path.Combine(root, "extensions.json");
        if (!File.Exists(registry)) return fallback;
        // VS Code can retire the versioned extension directory at any update.
        // Read only the registered OpenAI extension in the selected installation.
        try
        {
            using var extensions = JsonDocument.Parse(File.ReadAllText(registry));
            var matches = new List<string>();
            foreach (var ext in extensions.RootElement.EnumerateArray())
            {
                if (!ext.TryGetProperty("identifier", out var identifier) ||
                    !identifier.TryGetProperty("id", out var id) || id.GetString() != "openai.chatgpt" ||
                    !ext.TryGetProperty("relativeLocation", out var location)) continue;
                var name = location.GetString() ?? "";
                if (!name.StartsWith("openai.chatgpt-", StringComparison.OrdinalIgnoreCase) || Path.GetFileName(name) != name) continue;
                var exe = Path.Combine(root, name, "bin", "windows-x86_64", "codex.exe");
                if (File.Exists(exe)) matches.Add(exe);
            }
            if (matches.Count == 1) return matches[0];
        }
        catch (JsonException) { }
        catch (IOException) { }
        return fallback;
    }

    private static bool IsIdeServer(string[] args)
    {
        int i = 0;
        while (i + 1 < args.Length && args[i] is "-c" or "--config" or "--enable" or "--disable") i += 2;
        return i < args.Length && args[i] == "app-server" &&
            args.Skip(i + 1).All(arg => arg == "--analytics-default-enabled");
    }

    private static async Task<ClientWebSocket> Connect(Process server, HttpMessageInvoker http)
    {
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        while (!server.HasExited)
        {
            var wire = new ClientWebSocket();
            try
            {
                // The handler dials only the configured Unix-domain socket.
                await wire.ConnectAsync(new Uri("ws://localhost/"), http, timeout.Token);
                return wire;
            }
            catch (WebSocketException) { wire.Dispose(); }
            catch { wire.Dispose(); throw; }
            await Task.Delay(80, timeout.Token);
        }
        throw new IOException("Native App Server exited during startup.");
    }

    private static async Task ToCodex(Stream input, ClientWebSocket wire)
    {
        using var reader = new StreamReader(input, Utf8, detectEncodingFromByteOrderMarks: false);
        while (await reader.ReadLineAsync() is { } line)
        {
            if (Utf8.GetByteCount(line) > MessageLimit) throw new InvalidDataException();
            await wire.SendAsync(Utf8.GetBytes(line).AsMemory(), WebSocketMessageType.Text, true, CancellationToken.None);
        }
    }

    private static async Task ToIde(ClientWebSocket wire, Stream output)
    {
        var buffer = new byte[32768];
        var newline = new byte[] { (byte)'\n' };
        var message = new ArrayBufferWriter<byte>();
        while (true)
        {
            var frame = await wire.ReceiveAsync(buffer.AsMemory(), CancellationToken.None);
            if (frame.MessageType == WebSocketMessageType.Close) return;
            if (frame.MessageType != WebSocketMessageType.Text || message.WrittenCount + frame.Count > MessageLimit)
                throw new InvalidDataException();
            message.Write(buffer.AsSpan(0, frame.Count));
            if (!frame.EndOfMessage) continue;
            // Compact App Server JSON is a single JSONL record. Preserve even
            // formatted JSON if a future version emits literal line breaks.
            if (message.WrittenSpan.IndexOfAny((byte)'\r', (byte)'\n') >= 0)
            {
                using var parsed = JsonDocument.Parse(message.WrittenMemory);
                using var writer = new Utf8JsonWriter(output);
                parsed.RootElement.WriteTo(writer);
                await writer.FlushAsync();
            }
            else await output.WriteAsync(message.WrittenMemory);
            await output.WriteAsync(newline);
            await output.FlushAsync();
            message.Clear();
        }
    }
}
