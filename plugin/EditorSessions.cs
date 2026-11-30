using System.Diagnostics;
using System.Net;
using System.Security;
using System.Security.Authentication;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.RegularExpressions;
using Jellyfin.Data;
using Jellyfin.Data.Queries;
using Jellyfin.Database.Implementations.Entities;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Common.Net;
using MediaBrowser.Controller.Devices;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Session;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;

namespace Jellyfin.Plugin.MetadataEditor;

internal sealed record EditorSession(string Key, string Csrf, Guid UserId, string Token, string Device, DateTimeOffset Created, string? TailnetLogin = null)
{
    public DateTimeOffset Used { get; set; } = Created;
}

internal sealed class Budget(int limit, TimeSpan period, int capacity = 2048)
{
    private readonly Dictionary<string, Queue<DateTimeOffset>> _keys = new(StringComparer.OrdinalIgnoreCase);
    public bool Take(string key, bool record = true)
    {
        lock (_keys)
        {
            var cutoff = DateTimeOffset.UtcNow - period;
            if (!_keys.TryGetValue(key, out var events))
            {
                if (!record)
                    return true;
                if (_keys.Count >= capacity)
                {
                    foreach (var empty in _keys.Where(pair => pair.Value.TryPeek(out var first) && first <= cutoff
                        && pair.Value.Last() <= cutoff).Select(pair => pair.Key).ToArray())
                        _keys.Remove(empty);
                    if (_keys.Count >= capacity)
                        return false;
                }
                events = new Queue<DateTimeOffset>();
                _keys.Add(key, events);
            }
            while (events.TryPeek(out var stamp) && stamp <= cutoff)
                events.Dequeue();
            if (events.Count >= limit)
                return false;
            if (record)
                events.Enqueue(DateTimeOffset.UtcNow);
            return true;
        }
    }

    public void Reset(string key)
    {
        lock (_keys)
            _keys.Remove(key);
    }
}

internal sealed class EditorSessions(EditorAccess access, EditorState state, ISessionManager jellyfin,
    IDeviceManager devices, INetworkManager network, IUserManager users)
{
    public const string Cookie = "jme_plugin_session";
    private readonly Dictionary<string, EditorSession> _sessions = new(StringComparer.Ordinal);
    private readonly SemaphoreSlim _login = new(1);
    private readonly Budget _loginRate = new(20, TimeSpan.FromMinutes(15));
    private readonly Budget _anonymousRate = new(120, TimeSpan.FromMinutes(1));
    private readonly Budget _failClient = new(10, TimeSpan.FromMinutes(15));
    private readonly Budget _failUser = new(5, TimeSpan.FromMinutes(15));
    private readonly Budget _failGlobal = new(40, TimeSpan.FromMinutes(15));
    private readonly Budget _requests = new(600, TimeSpan.FromMinutes(1));

    private static IPAddress? Address(HttpContext http) => http.Connection.RemoteIpAddress is { } ip
        ? ip.IsIPv4MappedToIPv6 ? ip.MapToIPv4() : ip : null;

    private static string Endpoint(HttpContext http) => Address(http)?.ToString() ?? "unknown";

    public static bool SecureTransport(HttpContext http) => http.Request.IsHttps;

    internal static bool ValidTailnetLogin(string value) =>
        Regex.IsMatch(value, @"\A[A-Za-z0-9._%+@:\-]{1,254}\z", RegexOptions.CultureInvariant);

    private byte[]? TailnetKey()
    {
        if (!OperatingSystem.IsLinux())
            return null;
        try
        {
            var path = Path.Combine(state.Root, "tailnet-proxy.key");
            var file = new FileInfo(path);
            if (file.LinkTarget is not null || !file.Exists || file.Length is not (64 or 65)
                || (File.GetUnixFileMode(path) & (UnixFileMode.GroupRead | UnixFileMode.GroupWrite | UnixFileMode.GroupExecute
                    | UnixFileMode.OtherRead | UnixFileMode.OtherWrite | UnixFileMode.OtherExecute)) != 0)
                return null;
            var text = File.ReadAllText(path).TrimEnd('\n');
            return text.Length == 64 && text.All(char.IsAsciiHexDigit) ? Convert.FromHexString(text) : null;
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return null;
        }
    }

    public bool TailnetConfigured => TailnetKey() is not null;

    private string? TailnetLogin(HttpContext http)
    {
        if (!EditorAccess.Settings.RequireTailnetIdentity)
            return null;
        var logins = http.Request.Headers["Tailscale-User-Login"];
        var proof = http.Request.Headers["X-JME-Tailnet-Proxy"];
        if (logins.Count != 1 || logins[0] is not { } login || !ValidTailnetLogin(login)
            || proof.Count != 1 || proof[0] is not { Length: 64 } key || !key.All(char.IsAsciiHexDigit)
            || TailnetKey() is not { } expected || !CryptographicOperations.FixedTimeEquals(expected, Convert.FromHexString(key)))
            return null;
        return login;
    }

    private static bool IdentityAllowed(Principal principal, string? login) => EditorAccess.Settings.RequireTailnetIdentity
        ? login is not null && principal.Grant.TailnetLogins.Contains(login, StringComparer.OrdinalIgnoreCase)
        : login is null && principal.Grant.TailnetLogins.Length == 0;

    public static void CheckTransport(HttpContext http)
    {
        if (!SecureTransport(http))
            throw EditorError.Forbidden();
        var expected = EditorAccess.Settings.PublicOrigin.TrimEnd('/');
        var origin = http.Request.Scheme + "://" + http.Request.Host;
        if (expected.Length != 0 && !string.Equals(expected, origin, StringComparison.OrdinalIgnoreCase))
            throw EditorError.Forbidden();
    }

    public static void CheckWrite(HttpContext http, EditorSession? session = null, bool checkConfiguredOrigin = true)
    {
        if (checkConfiguredOrigin)
            CheckTransport(http);
        else if (!SecureTransport(http))
            throw EditorError.Forbidden();
        var origin = http.Request.Scheme + "://" + http.Request.Host;
        if (!string.Equals(http.Request.Headers.Origin, origin, StringComparison.OrdinalIgnoreCase)
            || http.Request.Headers["X-Requested-With"] != "jme")
            throw EditorError.Forbidden();
        if (session is null)
            return;
        var csrf = http.Request.Headers["X-CSRF-Token"].ToString();
        if (csrf.Length != session.Csrf.Length || !CryptographicOperations.FixedTimeEquals(Encoding.ASCII.GetBytes(csrf), Encoding.ASCII.GetBytes(session.Csrf)))
            throw EditorError.Forbidden();
    }

    private static CookieOptions Options(HttpContext http) => new()
    {
        HttpOnly = true, Secure = true, SameSite = SameSiteMode.Strict,
        Path = http.Request.PathBase.Add("/MetadataEditor").Value, IsEssential = true
    };

    private static string RandomKey() => Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32));
    private static string Hash(string key) => Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(key)));

    public async Task<(Principal Principal, EditorSession Session)> Login(HttpContext http, string? name, string? password)
    {
        access.Available();
        var endpoint = Endpoint(http);
        if (!_loginRate.Take(endpoint) || !_failClient.Take(endpoint, false) || !_failGlobal.Take("*", false))
            throw RateLimited();
        if (!await _login.WaitAsync(0, http.RequestAborted))
            throw RateLimited();
        var started = Stopwatch.StartNew();
        var tailnet = TailnetLogin(http);
        User? user = null;
        try
        {
            name = name?.Normalize().Trim();
            if (name is { Length: > 0 and <= 128 } && !name.Any(char.IsControl))
                user = access.FindUser(name);
            if (user is not null && !_failUser.Take(user.Id.ToString("N"), false))
                throw RateLimited();
            var principal = user is null ? null : access.Resolve(user.Id);
            var device = user is null ? "" : "jme-plugin-" + user.Id.ToString("N");
            var threshold = user?.LoginAttemptsBeforeLockout is > 0 ? user.LoginAttemptsBeforeLockout.Value
                : user?.HasPermission(PermissionKind.IsAdministrator) == true ? 5 : 3;
            if (principal is not null && password is { Length: <= 1024 } && user!.InvalidLoginAttemptCount < threshold - 1
                && Allowed(principal, device, http) && IdentityAllowed(principal, tailnet))
            {
                try
                {
                    var verified = await users.AuthenticateUser(user.Username, password, endpoint, isUserSession: true);
                    if (verified?.Id != user.Id || access.Resolve(user.Id) is not { } refreshed || !Allowed(refreshed, device, http) || !IdentityAllowed(refreshed, tailnet))
                        throw new AuthenticationException();
                    // Host token rotation also calls Logout. Revoke only this editor
                    // device after the host has verified the password.
                    var previous = devices.GetDevices(new DeviceQuery { DeviceId = device, UserId = user.Id }).Items;
                    foreach (var old in previous)
                        await RevokeToken(new EditorSession("", "", user.Id, old.AccessToken, device, DateTimeOffset.UtcNow));
                    var result = await jellyfin.AuthenticateDirect(new AuthenticationRequest
                    {
                        UserId = verified.Id, Username = verified.Username, DeviceId = device, DeviceName = "Metadata Editor",
                        App = "Metadata Editor", AppVersion = Plugin.PluginVersion, RemoteEndPoint = endpoint
                    });
                    if (result.User.Id == user.Id && !string.IsNullOrEmpty(result.AccessToken))
                    {
                        var raw = RandomKey();
                        var session = new EditorSession(Hash(raw), RandomKey(), user.Id, result.AccessToken, device, DateTimeOffset.UtcNow, tailnet);
                        List<EditorSession> expired;
                        lock (_sessions)
                        {
                            refreshed = access.Resolve(user.Id);
                            expired = _sessions.Values.Where(Expired).ToList();
                            foreach (var old in expired)
                                _sessions.Remove(old.Key);
                            // Jellyfin reuses a token for the same device. Replace previous editor sessions.
                            foreach (var old in _sessions.Values.Where(old => old.UserId == user.Id).ToArray())
                                _sessions.Remove(old.Key);
                            if (_sessions.Count >= 256)
                            {
                                var oldest = _sessions.Values.MinBy(old => old.Used)!;
                                _sessions.Remove(oldest.Key);
                                expired.Add(oldest);
                            }
                            if (refreshed is not null && Allowed(refreshed, device, http) && IdentityAllowed(refreshed, tailnet))
                                _sessions.Add(session.Key, session);
                            else
                                refreshed = null;
                        }
                        if (refreshed is null)
                        {
                            await RevokeToken(session);
                            throw new AuthenticationException();
                        }
                        state.Event("security", "login", "success", user.Id, user.Username, Correlation(http));
                        foreach (var old in expired.Where(old => old.UserId != user.Id))
                            await RevokeToken(old);
                        _failUser.Reset(user.Id.ToString("N"));
                        http.Response.Cookies.Append(Cookie, raw, Options(http));
                        return (refreshed, session);
                    }
                    if (!string.IsNullOrEmpty(result.AccessToken))
                        await RevokeToken(new EditorSession("", "", result.User.Id, result.AccessToken, device, DateTimeOffset.UtcNow));
                }
                catch (Exception e) when (e is AuthenticationException or SecurityException or UnauthorizedAccessException)
                {
                    // Preserve one failure response and never report Jellyfin's message to the caller.
                }
            }
            if (user is not null)
                _failUser.Take(user.Id.ToString("N"));
            _failClient.Take(endpoint);
            _failGlobal.Take("*");
            state.Denied("login", 401, user?.Id, Correlation(http));
            throw new EditorError(401, "login_failed", "Sign-in failed. Check your user name and password.");
        }
        finally
        {
            var delay = TimeSpan.FromSeconds(1) - started.Elapsed;
            if (delay > TimeSpan.Zero)
                await Task.Delay(delay);
            _login.Release();
        }
    }

    private bool Allowed(Principal p, string device, HttpContext http) =>
        (p.User.HasPermission(PermissionKind.EnableRemoteAccess) || (Address(http) is { } ip && network.IsInLocalNetwork(ip)))
        && devices.CanAccessDevice(p.User, device);

    private static bool Expired(EditorSession session) =>
        DateTimeOffset.UtcNow - session.Used >= TimeSpan.FromSeconds(EditorAccess.Settings.SessionIdleSeconds)
        || DateTimeOffset.UtcNow - session.Created >= TimeSpan.FromSeconds(EditorAccess.Settings.SessionAbsoluteSeconds);

    public async Task<(Principal Principal, EditorSession Session)?> Validate(HttpContext http, bool budget)
    {
        if (!SecureTransport(http) || !access.Supported)
            return null;
        CheckTransport(http);
        if (budget && !_anonymousRate.Take(Endpoint(http)))
            throw RateLimited();
        if (!http.Request.Cookies.TryGetValue(Cookie, out var raw) || raw.Length != 64)
            return null;
        EditorSession? session;
        lock (_sessions)
            session = _sessions.GetValueOrDefault(Hash(raw));
        if (session is null)
            return null;

        var tailnet = TailnetLogin(http);
        // An unbound ingress must not be able to terminate a bound session.
        if (!string.Equals(tailnet, session.TailnetLogin, StringComparison.OrdinalIgnoreCase))
            return null;
        var principal = Expired(session) ? null : access.Resolve(session.UserId);
        if (principal is not null && Allowed(principal, session.Device, http) && IdentityAllowed(principal, tailnet))
        {
            if (budget && !_requests.Take(principal.User.Id.ToString("N")))
                throw RateLimited();
            var live = await jellyfin.GetSessionByAuthenticationToken(session.Token, session.Device, Endpoint(http));
            if (live?.UserId == session.UserId && live.DeviceId == session.Device)
            {
                lock (_sessions)
                {
                    if (_sessions.GetValueOrDefault(session.Key) != session)
                        return null;
                    principal = access.Resolve(session.UserId);
                    if (principal is not null && !Expired(session) && Allowed(principal, session.Device, http) && IdentityAllowed(principal, tailnet))
                    {
                        session.Used = DateTimeOffset.UtcNow;
                        return (principal, session);
                    }
                }
            }
        }
        await Remove(http, session, "session_ended");
        return null;
    }

    public async Task Remove(HttpContext http, EditorSession session, string reason)
    {
        bool removed;
        lock (_sessions)
            removed = _sessions.Remove(session.Key);
        if (removed)
        {
            state.InvalidateOperation(session.UserId);
            await _login.WaitAsync();
            try
            {
                await RevokeToken(session);
                state.Event("security", reason, "success", session.UserId, access.UserById(session.UserId)?.Username, Correlation(http));
            }
            finally
            {
                _login.Release();
            }
        }
        http.Response.Cookies.Delete(Cookie, Options(http));
    }

    public async Task RevokeUsers(Guid? user = null)
    {
        lock (_sessions)
        {
            foreach (var session in _sessions.Values.Where(session => user is null || session.UserId == user).ToArray())
                _sessions.Remove(session.Key);
        }
        await _login.WaitAsync();
        try
        {
            // Sweep the native devices as well, including credentials left by a server restart.
            var editorDevices = devices.GetDevices(new DeviceQuery { UserId = user }).Items
                .Where(device => device.DeviceId == "jme-plugin-" + device.UserId.ToString("N")).ToArray();
            foreach (var device in editorDevices)
                await RevokeToken(new EditorSession("", "", device.UserId, device.AccessToken, device.DeviceId, DateTimeOffset.UtcNow));
        }
        finally
        {
            _login.Release();
        }
    }

    public void AuditChallenge(HttpContext http, int status) => state.Denied("session_access", status, null, Correlation(http));

    // Jellyfin 12.2 Logout logs the full token. Use its device revocation and session
    // termination primitives directly so the editor does not write credentials to logs.
    private async Task RevokeToken(EditorSession session)
    {
        var device = devices.GetDevices(new DeviceQuery { AccessToken = session.Token, Limit = 1 }).Items.SingleOrDefault();
        if (device is not null && device.DeviceId == session.Device && device.UserId == session.UserId)
            await devices.DeleteDevice(device);
        foreach (var live in jellyfin.Sessions.Where(live => live.DeviceId == session.Device && live.UserId == session.UserId).ToArray())
            await jellyfin.ReportSessionEnded(live.Id);
    }

    public static string? Correlation(HttpContext http) => http.Response.Headers["X-Request-Id"].FirstOrDefault();

    internal static EditorError RateLimited() => new(429, "rate_limited", "Too many requests. Please wait and try again.");
}

internal sealed class EditorAuthentication(IOptionsMonitor<AuthenticationSchemeOptions> options, ILoggerFactory logger,
    UrlEncoder encoder, EditorSessions sessions) : AuthenticationHandler<AuthenticationSchemeOptions>(options, logger, encoder)
{
    public const string SchemeName = "MetadataEditorSession";
    internal static readonly object Validated = new();
    private EditorError? _failure;

    protected override async Task<AuthenticateResult> HandleAuthenticateAsync()
    {
        try
        {
            var valid = await sessions.Validate(Context, budget: true);
            if (valid is null)
                return AuthenticateResult.NoResult();
            Context.Items[Validated] = valid.Value;
            var identity = new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, valid.Value.Principal.User.Id.ToString("N"))], SchemeName);
            return AuthenticateResult.Success(new AuthenticationTicket(new ClaimsPrincipal(identity), SchemeName));
        }
        catch (Exception e) when (e is not OperationCanceledException)
        {
            _failure = e as EditorError ?? EditorError.Unavailable();
            return AuthenticateResult.Fail(_failure);
        }
    }

    protected override async Task HandleChallengeAsync(AuthenticationProperties properties)
    {
        var error = _failure ?? EditorError.Unauthorized();
        Response.Headers["X-Request-Id"] = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(12));
        sessions.AuditChallenge(Context, error.Status);
        Response.StatusCode = error.Status;
        Response.Headers.CacheControl = "no-store";
        Response.Headers["X-Content-Type-Options"] = "nosniff";
        await Response.WriteAsJsonAsync(new { error = error.Code, message = error.Message });
    }
}
