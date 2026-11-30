using MediaBrowser.Model.Tasks;
using Microsoft.Extensions.DependencyInjection;

namespace Jellyfin.Plugin.MetadataEditor;

public sealed class RetentionTask(IServiceProvider services) : IScheduledTask
{
    public string Name => "Prune Metadata Editor history";
    public string Description => "Apply Metadata Editor audit and artwork retention limits.";
    public string Category => "Metadata Editor";
    public string Key => "MetadataEditorRetention";

    public IEnumerable<TaskTriggerInfo> GetDefaultTriggers() =>
        [new() { Type = TaskTriggerInfoType.IntervalTrigger, IntervalTicks = TimeSpan.FromDays(1).Ticks }];

    public async Task ExecuteAsync(IProgress<double> progress, CancellationToken cancellationToken)
    {
        var access = services.GetRequiredService<EditorAccess>();
        if (!access.Supported)
            return;
        var state = services.GetRequiredService<EditorState>();
        await state.Mutation.WaitAsync(cancellationToken);
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            var removed = state.Purge(EditorAccess.Settings);
            state.Event("admin", "scheduled_purge", "applied", null, null, null, Api.Value(new { removed }));
            progress.Report(100);
        }
        finally
        {
            state.Mutation.Release();
        }
    }
}
