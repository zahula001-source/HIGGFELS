using System;
using System.IO;
using System.Linq;
using System.Windows.Forms;

namespace HiggsfieldPortable
{
    internal static class PortableTests
    {
        [STAThread]
        public static int Main()
        {
            var scratch = Path.Combine(Path.GetTempPath(), "Higgsfield test " + Guid.NewGuid().ToString("N"));
            try
            {
                var store = new WorkspaceStore(Path.Combine(scratch, "data"));
                var state = store.Load();
                Require(state.Profiles.Count == 0 && state.Drafts.Count == 0, "Fresh install must be empty.");
                var a = new Profile { Name = "Hồ sơ thử", Tag = "seedance 2.5-60s", Browser = "Chrome" };
                var b = new Profile { Name = "Một hồ sơ khác", Browser = "Edge" };
                state.Profiles.AddRange(new[] { a, b });
                state.Drafts.Add(new Draft {
                    Title = "Cảnh thử", Prompt = "Nắng qua cửa sổ", ProfileId = a.Id,
                    Model = "Genjutsu Lite", Status = "Đang tạo video"
                });
                store.Save(state);
                a.Tag = "đã xem";
                store.Save(state);
                state = store.Load();
                Require(state.Profiles[0].Tag == "đã xem", "Atomic replacement lost tag.");
                Require(state.Drafts.Single().Prompt == "Nắng qua cửa sổ" && state.Drafts.Single().ProfileId == a.Id,
                    "Draft was not restored.");
                var dirA = BrowserLauncher.ProfileDirectory(store.DataDir, a);
                var dirB = BrowserLauncher.ProfileDirectory(store.DataDir, b);
                Require(dirA != dirB, "Profiles share a user-data directory.");
                var startInfo = BrowserLauncher.Prepare("chrome.exe", store.DataDir, a, state.Drafts[0].Model);
                Require(startInfo.Arguments == "--user-data-dir=\"" + dirA
                    + "\" --new-window https://higgsfield.ai/ai/video?model=genjutsu-lite" && !startInfo.UseShellExecute,
                    "Unexpected browser command.");
                try
                {
                    BrowserLauncher.ProfileDirectory(store.DataDir, new Profile { Id = ".." });
                    throw new InvalidOperationException("Unsafe profile ID accepted.");
                }
                catch (ArgumentException) { }
                Application.EnableVisualStyles();
                using (var window = new Dashboard(store, state))
                {
                    var tabs = window.Controls.OfType<TabControl>().Single();
                    Require(tabs.TabPages.Count == 2, "Missing profile or video tab.");
                }
                Console.WriteLine("PASS: empty workspace, profile isolation, persistent drafts, Chrome arguments, dashboard.");
                return 0;
            }
            finally
            {
                if (Directory.Exists(scratch) && Path.GetDirectoryName(Path.GetFullPath(scratch)) ==
                    Path.GetDirectoryName(Path.GetFullPath(Path.Combine(Path.GetTempPath(), "unused"))))
                    Directory.Delete(scratch, true);
            }
        }

        private static void Require(bool condition, string message)
        {
            if (!condition) throw new InvalidOperationException(message);
        }
    }
}
