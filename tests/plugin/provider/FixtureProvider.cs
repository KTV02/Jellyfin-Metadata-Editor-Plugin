using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Model.Providers;

namespace Jellyfin.MetadataEditor.Fixtures;

// Fixture-only provider. It returns no results during library scans and never
// performs network requests.
public sealed class FixtureProvider : IRemoteMetadataProvider<Movie, MovieInfo>
{
    public string Name => "Metadata Editor Fixture";

    public Task<HttpResponseMessage> GetImageResponse(string url, CancellationToken cancellationToken) =>
        Task.FromResult(new HttpResponseMessage(System.Net.HttpStatusCode.NotFound));

    public Task<IEnumerable<RemoteSearchResult>> GetSearchResults(MovieInfo searchInfo, CancellationToken cancellationToken)
    {
        if (searchInfo.ProviderIds.TryGetValue("Imdb", out var imdb) && imdb == "tt9999991" && string.IsNullOrEmpty(searchInfo.Name))
        {
            IEnumerable<RemoteSearchResult> results =
            [
                new() { Name = "Wrong fixture match", ProviderIds = new() { ["Imdb"] = "tt9999992" } },
                new() { Name = "Matched fixture", ProductionYear = 2025, ProviderIds = new() { ["Tmdb"] = "999991" } }
            ];
            return Task.FromResult(results);
        }
        if (searchInfo.Name == "Find fixture")
            return Task.FromResult<IEnumerable<RemoteSearchResult>>(
                [new() { Name = "Title search fixture", ProviderIds = new() { ["Tmdb"] = "999991" } }]);
        return Task.FromResult(Enumerable.Empty<RemoteSearchResult>());
    }

    public Task<MetadataResult<Movie>> GetMetadata(MovieInfo info, CancellationToken cancellationToken)
    {
        if (!info.ProviderIds.TryGetValue("Imdb", out var imdb) || imdb != "tt9999991")
            return Task.FromResult(new MetadataResult<Movie>());
        return Task.FromResult(new MetadataResult<Movie>
        {
            HasMetadata = true,
            People = [new() { Name = "Fixture Provider Person" }],
            Item = new Movie
            {
                Name = "Matched fixture", ProductionYear = 2025, Overview = "Synthetic ID match",
                ProviderIds = new() { ["Imdb"] = imdb, ["Tmdb"] = "999991" },
                Tags = ["provider tag must stay out"]
            }
        });
    }
}

public sealed class FixtureEpisodeProvider : IRemoteMetadataProvider<Episode, EpisodeInfo>
{
    public string Name => "Metadata Editor Fixture";

    public Task<HttpResponseMessage> GetImageResponse(string url, CancellationToken cancellationToken) =>
        Task.FromResult(new HttpResponseMessage(System.Net.HttpStatusCode.NotFound));

    public Task<IEnumerable<RemoteSearchResult>> GetSearchResults(EpisodeInfo info, CancellationToken cancellationToken) =>
        Task.FromResult(Enumerable.Empty<RemoteSearchResult>());

    public async Task<MetadataResult<Episode>> GetMetadata(EpisodeInfo info, CancellationToken cancellationToken)
    {
        var gate = Environment.GetEnvironmentVariable("JME_FIXTURE_GATE");
        if (gate is not null && File.Exists(Path.Combine(gate, "enable-episode")))
        {
            File.WriteAllText(Path.Combine(gate, $"episode-{info.IndexNumber}"), "");
            if (info.IndexNumber == 1)
                await Task.Delay(TimeSpan.FromSeconds(20), cancellationToken);
        }
        return new();
    }
}

public sealed class FixtureMetadataSaver : IMetadataSaver
{
    public string Name => "Metadata Editor Fixture";

    public bool IsEnabledFor(BaseItem item, ItemUpdateType updateType) => item is Series or Episode;

    public async Task SaveAsync(BaseItem item, CancellationToken cancellationToken)
    {
        var gate = Environment.GetEnvironmentVariable("JME_FIXTURE_GATE");
        if (gate is null || !File.Exists(Path.Combine(gate, "enable-saver")))
            return;
        if (item is Episode)
        {
            File.WriteAllText(Path.Combine(gate, "saving-episode"), "");
            return;
        }
        File.WriteAllText(Path.Combine(gate, "saving-series"), "");
        for (var count = 0; count < 200 && !File.Exists(Path.Combine(gate, "release-saver")); count++)
            await Task.Delay(100, cancellationToken);
    }
}
