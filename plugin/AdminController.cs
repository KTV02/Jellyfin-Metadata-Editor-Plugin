using System.Text.Json;
using System.Text.Json.Nodes;
using Jellyfin.Data;
using Jellyfin.Database.Implementations.Entities;
using Jellyfin.Database.Implementations.Enums;
using System.Net;
using System.Net.Sockets;
using MediaBrowser.Common.Api;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Net;
using MediaBrowser.Controller;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.DependencyInjection;

namespace Jellyfin.Plugin.MetadataEditor;

[ApiController]
[Route("MetadataEditor/admin")]
[Authorize(Policy = Policies.RequiresElevation)]
[EditorResponses]
public sealed class AdminController(IServiceProvider services) : ControllerBase
{
    private EditorAccess Access => services.GetRequiredService<EditorAccess>();
    private EditorState State => services.GetRequiredService<EditorState>();
    private EditorSessions Sessions => services.GetRequiredService<EditorSessions>();
    private static readonly SemaphoreSlim Policy = new(1);

    private User Administrator(bool requireHttps = true)
    {
        if (requireHttps && !Access.Supported)
            throw EditorError.Unavailable();
        if (requireHttps && !EditorSessions.SecureTransport(HttpContext))
            throw EditorError.Forbidden();
        // These claim names are supplied by Jellyfin 12.2's authenticated
        // principal. The elevation policy also permits API keys.
        if (User.Identity?.IsAuthenticated != true || User.FindFirst("Jellyfin-IsApiKey")?.Value.Equals("true", StringComparison.OrdinalIgnoreCase) == true
            || !Guid.TryParse(User.FindFirst("Jellyfin-UserId")?.Value, out var id)
            || Access.UserById(id) is not { } user || !EditorAccess.Enabled(user) || !user.HasPermission(PermissionKind.IsAdministrator))
            throw EditorError.Forbidden();
        return user;
    }

    [HttpGet("state")]
    public IActionResult Overview()
    {
        Administrator();
        return Ok(new
        {
            plugin = Plugin.PluginVersion, server = Access.ServerVersion, supported = Access.Supported, ready = State.Ready(),
            editorUrl = $"{Request.Scheme}://{Request.Host}{Request.PathBase}/MetadataEditor/",
            tailnetProxyKeyReady = Sessions.TailnetConfigured,
            settings = JsonSerializer.SerializeToNode(EditorAccess.Settings, Api.Json),
            users = Access.Users().Select(user => new { id = user.Id.ToString("N"), name = user.Username,
                disabled = user.HasPermission(PermissionKind.IsDisabled) }).ToArray(),
            libraries = Access.PhysicalLibraries().Select(folder => new { id = folder.Id.ToString("N"), name = folder.Name }).ToArray(),
            grants = State.Grants().Select(grant => new { userId = grant.UserId.ToString("N"), name = Access.UserById(grant.UserId)?.Username ?? grant.Name,
                role = grant.Role, reviewRequired = grant.ReviewRequired, libraryIds = grant.LibraryIds.Select(id => id.ToString("N")),
                tailnetLogins = grant.TailnetLogins, note = grant.Note, withheld = State.GrantWithheld(grant.UserId) }).ToArray()
        });
    }

    // Read-only setup check for the plugin's dashboard page. It deliberately
    // works over plain HTTP so it can explain why the HTTPS-only pages refuse
    // the connection. It reports only what an administrator can already see
    // in Jellyfin's networking settings and their own request.
    [HttpGet("setup")]
    public IActionResult Setup()
    {
        Administrator(requireHttps: false);
        var network = services.GetRequiredService<IConfigurationManager>().GetNetworkConfiguration();
        var host = services.GetRequiredService<IServerApplicationHost>();
        var peer = HttpContext.Connection.RemoteIpAddress is { } ip && ip.IsIPv4MappedToIPv6 ? ip.MapToIPv4() : HttpContext.Connection.RemoteIpAddress;
        var forwarded = Request.Headers["X-Forwarded-Proto"].ToString().Split(',')[0].Trim().ToLowerInvariant();
        var settings = EditorAccess.Settings;
        return Ok(new
        {
            plugin = Plugin.PluginVersion, server = Access.ServerVersion, supported = Access.Supported, ready = State.Ready(),
            pendingRestart = host.HasPendingRestart,
            https = Request.IsHttps,
            origin = $"{Request.Scheme}://{Request.Host}",
            peer = peer?.ToString(), peerKind = PeerKind(peer),
            forwardedProto = forwarded is "http" or "https" ? forwarded : forwarded.Length == 0 ? null : "other",
            // Jellyfin ignores forwarded headers while Known Proxies is empty.
            // Otherwise ASP.NET also trusts loopback by default.
            peerTrusted = peer is not null && network.KnownProxies.Length != 0 && (IPAddress.IsLoopback(peer) || TrustedProxy(network.KnownProxies, peer)),
            knownProxies = network.KnownProxies.Length,
            jellyfinHttps = network.EnableHttps && !string.IsNullOrEmpty(network.CertificatePath),
            httpsPort = network.InternalHttpsPort,
            enabled = settings.Enabled, publicOrigin = settings.PublicOrigin, requireTailnetIdentity = settings.RequireTailnetIdentity,
            grants = Access.Supported && State.Ready() ? State.Grants().Length : 0
        });
    }

    private static bool TrustedProxy(string[] known, IPAddress peer) => known.Any(entry =>
        IPAddress.TryParse(entry, out var address) ? (address.IsIPv4MappedToIPv6 ? address.MapToIPv4() : address).Equals(peer)
        : System.Net.IPNetwork.TryParse(entry, out var range) && range.Contains(peer));

    private static string PeerKind(IPAddress? address)
    {
        if (address is null)
            return "unknown";
        if (IPAddress.IsLoopback(address))
            return "loopback";
        var b = address.GetAddressBytes();
        if (address.AddressFamily == AddressFamily.InterNetwork)
            return b[0] == 100 && (b[1] & 0xC0) == 64 ? "tailnet"
                : b[0] == 10 || (b[0] == 172 && (b[1] & 0xF0) == 16) || (b[0] == 192 && b[1] == 168) || (b[0] == 169 && b[1] == 254) ? "private" : "public";
        return (b[0] & 0xFE) == 0xFC || address.IsIPv6LinkLocal ? "private" : "public";
    }

    [EditorPolicyControl]
    [HttpPost("grants/{userId:guid}")]
    public async Task<IActionResult> Grant(Guid userId)
    {
        Administrator();
        EditorSessions.CheckWrite(HttpContext, checkConfiguredOrigin: false);
        var input = await Api.Object(Request, 8192);
        return await ChangePolicy(async admin =>
        {
            if (userId == Guid.Empty)
                throw EditorError.Invalid("Invalid user.");
            if (Api.Bool(input["revoke"]))
            {
                State.SaveGrant(null, userId, admin.Id, admin.Username, Correlation());
                State.InvalidateOperation(userId);
                await Sessions.RevokeUsers(userId);
                return Ok(new { status = "revoked" });
            }
            var user = Access.UserById(userId) ?? throw EditorError.Invalid("Unknown Jellyfin user.");
            var role = Api.String(input["role"]);
            if (role is not ("viewer" or "editor" or "reviewer"))
                throw EditorError.Invalid("Invalid role.");
            var libraries = List(input["libraryIds"], 100, 36).Select(s => Guid.TryParse(s, out var id) && id != Guid.Empty
                ? id : throw EditorError.Invalid("Invalid library ID.")).Distinct().ToArray();
            var known = Access.PhysicalLibraries().Select(folder => folder.Id).ToHashSet();
            if (libraries.Any(id => !known.Contains(id)))
                throw EditorError.Invalid("Unknown or unsupported library.");
            var logins = List(input["tailnetLogins"], 100, 254);
            if (logins.Any(login => !EditorSessions.ValidTailnetLogin(login)))
                throw EditorError.Invalid("Invalid tailnet login.");
            if (State.GrantWithheld(userId) && !Api.Bool(input["confirmPolicy"]))
                throw new EditorError(428, "confirmation_required", "Confirm the ingress, library and review policy before activating this imported grant.");
            var previous = State.Grant(userId);
            var grant = new Grant(user.Id, user.Username, role, role == "editor" && Api.Bool(input["reviewRequired"]), libraries, logins, Api.Text(input["note"], 500));
            State.SaveGrant(grant, user.Id, admin.Id, admin.Username, Correlation());
            State.InvalidateOperation(userId);
            if (previous is not null && !previous.TailnetLogins.SequenceEqual(logins, StringComparer.OrdinalIgnoreCase))
                await Sessions.RevokeUsers(userId);
            return Ok(new { status = "saved" });
        });
    }

    [EditorPolicyControl]
    [HttpPost("settings")]
    public async Task<IActionResult> SaveSettings()
    {
        Administrator();
        EditorSessions.CheckWrite(HttpContext, checkConfiguredOrigin: false);
        var input = await Api.Object(Request);
        return await ChangePolicy(admin => ApplySettings(input, admin));
    }

    private async Task<IActionResult> ApplySettings(JsonObject input, User admin)
    {
        Settings settings;
        try
        {
            var options = new JsonSerializerOptions(Api.Json) { UnmappedMemberHandling = System.Text.Json.Serialization.JsonUnmappedMemberHandling.Disallow };
            settings = input.Deserialize<Settings>(options) ?? throw EditorError.Invalid("Invalid settings.");
        }
        catch (JsonException)
        {
            throw EditorError.Invalid("Invalid settings.");
        }

        if (!ValidOrigin(settings.PublicOrigin) || settings.ReviewOperations is null || settings.ProtectedTags is null
            || settings.RemoteImageHosts is null || settings.ReviewOperations.Any(op => !EditorCommands.Operations.Contains(op))
            || settings.ProtectedTags.Length > 500 || settings.ProtectedTags.Any(tag => tag is not { Length: > 0 and <= 100 } || tag.Any(char.IsControl))
            || settings.RemoteImageHosts.Length > 100 || settings.RemoteImageHosts.Any(host =>
                host is not { Length: > 0 and <= 253 } || Uri.CheckHostName(host) != UriHostNameType.Dns)
            || settings.SessionIdleSeconds is < 300 or > 86400 || settings.SessionAbsoluteSeconds is < 600 or > 604800
            || settings.SessionIdleSeconds > settings.SessionAbsoluteSeconds || settings.BulkMaxEpisodes is < 1 or > 20000
            || settings.BulkCooldownSeconds is < 0 or > 86400 || settings.UploadMaxBytes is < 65536 or > (50 * 1024 * 1024)
            || settings.AuditRetentionDays is < 30 or > 36500 || settings.SecurityRetentionDays is < 7 or > 36500
            || settings.ArtworkHistoryMaxBytes is < 0 or > (8L * 1024 * 1024 * 1024)
            || settings.PendingRetentionDays is < 1 or > 365 || settings.PendingMaxRequests is < 1 or > 1000 || settings.PendingArtworkMaxBytes is < 0 or > (1024L * 1024 * 1024))
            throw EditorError.Invalid("One or more settings are out of range.");
        if (settings.Enabled && settings.RequireTailnetIdentity && (settings.PublicOrigin.Length == 0 || !Sessions.TailnetConfigured))
            throw EditorError.Invalid("Strict Tailnet identity requires an HTTPS origin and a private gateway key file.");
        var previous = EditorAccess.Settings;
        EditorAccess.PluginInstance.ApplySettings(settings);
        State.InvalidateOperation();
        if (!settings.Enabled || settings.PublicOrigin != previous.PublicOrigin || settings.RequireTailnetIdentity != previous.RequireTailnetIdentity)
            await Sessions.RevokeUsers();
        State.Event("admin", "save_settings", "applied", admin.Id, admin.Username, Correlation());
        return Ok(new { status = "applied" });
    }

    private static bool ValidOrigin(string? value) => value == "" || (value is { Length: <= 300 }
        && Uri.TryCreate(value, UriKind.Absolute, out var uri) && uri.Scheme == "https"
        && uri.UserInfo.Length == 0 && uri.GetLeftPart(UriPartial.Authority) == value);

    [HttpGet("audit")]
    public IActionResult Audit([FromQuery] string category = "admin", [FromQuery] long? before = null)
    {
        Administrator();
        if (category is not ("change" or "security" or "admin"))
            throw EditorError.Invalid("Unknown audit category.");
        return Ok(new { history = State.History(null, null, before, category).Take(100).Select(EditorCommands.ProjectAudit).ToArray() });
    }

    [HttpGet("verify")]
    public IActionResult Verify()
    {
        Administrator();
        return Ok(State.Verify());
    }

    [HttpPost("purge")]
    public Task<IActionResult> Purge() => Mutate(admin =>
    {
        var removed = State.Purge(EditorAccess.Settings);
        State.Event("admin", "purge", "applied", admin.Id, admin.Username, Correlation(), Api.Value(new { removed }));
        return Task.FromResult<IActionResult>(Ok(new { removed }));
    });

    private async Task<IActionResult> ChangePolicy(Func<User, Task<IActionResult>> action)
    {
        if (!await Policy.WaitAsync(0, HttpContext.RequestAborted))
            throw EditorSessions.RateLimited();
        try
        {
            return await action(Administrator());
        }
        finally
        {
            Policy.Release();
        }
    }

    private async Task<IActionResult> Mutate(Func<User, Task<IActionResult>> action)
    {
        Administrator();
        EditorSessions.CheckWrite(HttpContext, checkConfiguredOrigin: false);
        if (!await State.Mutation.WaitAsync(0, HttpContext.RequestAborted))
            throw EditorSessions.RateLimited();
        try
        {
            return await action(Administrator());
        }
        finally
        {
            State.Mutation.Release();
        }
    }

    private static string[] List(JsonNode? value, int limit, int length)
    {
        if (value is null)
            return [];
        if (value is not JsonArray array || array.Count > limit)
            throw EditorError.Invalid("Invalid list.");
        return array.Select(item => Api.Text(item, length)).Where(text => text.Length > 0).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
    }

    private string? Correlation() => EditorSessions.Correlation(HttpContext);
}
