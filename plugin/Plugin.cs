using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Plugins;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Plugins;
using MediaBrowser.Model.Plugins;
using MediaBrowser.Model.Serialization;
using Microsoft.AspNetCore.Authentication;
using Microsoft.Extensions.DependencyInjection;

namespace Jellyfin.Plugin.MetadataEditor;

public sealed class Settings : BasePluginConfiguration
{
    public bool Enabled { get; set; } = true;
    public bool RequireTailnetIdentity { get; set; }
    public string PublicOrigin { get; set; } = "";
    public string[] ReviewOperations { get; set; } = [];
    public string[] ProtectedTags { get; set; } = [];
    public int SessionIdleSeconds { get; set; } = 3600;
    public int SessionAbsoluteSeconds { get; set; } = 43200;
    public int BulkMaxEpisodes { get; set; } = 600;
    public int BulkCooldownSeconds { get; set; } = 600;
    public bool BulkRefuseWhileTranscoding { get; set; } = true;
    public int UploadMaxBytes { get; set; } = 15 * 1024 * 1024;
    public string[] RemoteImageHosts { get; set; } = ["image.tmdb.org", "artworks.thetvdb.com", "assets.fanart.tv", "m.media-amazon.com"];
    public int AuditRetentionDays { get; set; } = 1095;
    public int SecurityRetentionDays { get; set; } = 180;
    public int PendingRetentionDays { get; set; } = 30;
    public int PendingMaxRequests { get; set; } = 300;
    public long PendingArtworkMaxBytes { get; set; } = 128 * 1024 * 1024;
    public long ArtworkHistoryMaxBytes { get; set; } = 256 * 1024 * 1024;
}

public sealed class Plugin
    : BasePlugin<Settings>, IHasWebPages, IHasPluginConfiguration
{
    public static string PluginVersion => typeof(Plugin).Assembly.GetName().Version!.ToString();
    internal static Plugin? Instance { get; private set; }
    private Settings? _currentSettings;

    internal Settings CurrentSettings => Volatile.Read(ref _currentSettings) ?? Configuration;

    public Plugin(IApplicationPaths paths, IXmlSerializer serializer) : base(paths, serializer) => Instance = this;
    public override string Name => "Metadata Editor";
    public override Guid Id => new("b25fe03d-875b-4cb3-83de-b4b026207a65");
    public override string Description => "Let Jellyfin users edit metadata in the libraries you choose, with review and undo.";

    // The host's generic configuration endpoint also accepts API keys.
    // Settings changes enter through the plugin's human-admin endpoint.
    BasePluginConfiguration IHasPluginConfiguration.Configuration => new();

    public override void UpdateConfiguration(BasePluginConfiguration configuration) =>
        throw new UnauthorizedAccessException("Use Metadata Editor administration.");

    internal void ApplySettings(Settings settings)
    {
        if (!OperatingSystem.IsLinux())
            throw EditorError.Unavailable();
        Directory.CreateDirectory(Path.GetDirectoryName(ConfigurationFilePath)!);
        var temporary = ConfigurationFilePath + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            using (var file = new FileStream(temporary, new FileStreamOptions
            {
                Access = FileAccess.Write, Mode = FileMode.CreateNew,
                UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite
            }))
            {
                XmlSerializer.SerializeToStream(settings, file);
                file.Flush(true);
            }
            File.Move(temporary, ConfigurationFilePath, overwrite: true);
            Configuration = settings;
            Volatile.Write(ref _currentSettings, settings);
        }
        finally
        {
            File.Delete(temporary);
        }
    }

    public IEnumerable<PluginPageInfo> GetPages() =>
        [
            new() { Name = "MetadataEditorSettings", EmbeddedResourcePath = "Jellyfin.Plugin.MetadataEditor.dashboard.html" },
            new() { Name = "MetadataEditorSettingsJs", EmbeddedResourcePath = "Jellyfin.Plugin.MetadataEditor.dashboard.js" }
        ];
}

public sealed class Registration : IPluginServiceRegistrator
{
    public void RegisterServices(IServiceCollection services, IServerApplicationHost applicationHost)
    {
        services.AddSingleton<EditorState>();
        services.AddSingleton<EditorAccess>();
        services.AddSingleton<EditorSessions>();
        services.AddSingleton<MetadataFields>();
        services.AddSingleton<ProviderOperations>();
        services.AddSingleton<EditorCommands>();
        services.AddAuthentication()
            .AddScheme<AuthenticationSchemeOptions, EditorAuthentication>(EditorAuthentication.SchemeName, null);
        services.AddAuthorizationBuilder().AddPolicy(EditorAuthentication.SchemeName,
            policy => policy.AddAuthenticationSchemes(EditorAuthentication.SchemeName).RequireAuthenticatedUser());
    }
}
