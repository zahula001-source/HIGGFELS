using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Windows.Forms;

namespace HiggsfieldPortable
{
    [DataContract]
    internal sealed class Profile
    {
        [DataMember] public string Id = Guid.NewGuid().ToString("N");
        [DataMember] public string Name = "Profile mới";
        [DataMember] public string Tag = "";
        [DataMember] public string Browser = "Chrome";
        [DataMember] public bool Archived;
        public override string ToString()
        {
            return Name + (string.IsNullOrWhiteSpace(Tag) ? "" : " · " + Tag) + (Archived ? " [Đã ẩn]" : "");
        }
    }

    [DataContract]
    internal sealed class Draft
    {
        [DataMember] public string Title = "Video mới";
        [DataMember] public string ProfileId = "";
        [DataMember] public string Prompt = "";
        [DataMember] public string Model = "Genjutsu";
        [DataMember] public string Status = "Bản nháp";
        [DataMember] public List<string> Media = new List<string>();
        public override string ToString() { return Title + " · " + Status; }
    }

    [DataContract]
    internal sealed class Workspace
    {
        [DataMember] public List<Profile> Profiles = new List<Profile>();
        [DataMember] public List<Draft> Drafts = new List<Draft>();
    }

    internal sealed class WorkspaceStore
    {
        private readonly string path;
        private readonly DataContractJsonSerializer serializer = new DataContractJsonSerializer(typeof(Workspace));
        public WorkspaceStore(string dataDir)
        {
            DataDir = dataDir;
            path = Path.Combine(dataDir, "workspace.json");
        }
        public string DataDir { get; private set; }

        public Workspace Load()
        {
            if (!File.Exists(path)) return new Workspace();
            using (var file = File.OpenRead(path))
                return (Workspace)serializer.ReadObject(file);
        }

        public void Save(Workspace state)
        {
            Directory.CreateDirectory(DataDir);
            string temp = Path.Combine(DataDir, Guid.NewGuid().ToString("N") + ".tmp");
            try
            {
                using (var file = new FileStream(temp, FileMode.CreateNew, FileAccess.Write))
                    serializer.WriteObject(file, state);
                if (File.Exists(path)) File.Replace(temp, path, null);
                else File.Move(temp, path);
            }
            finally
            {
                if (File.Exists(temp)) File.Delete(temp);
            }
        }
    }

    internal static class BrowserLauncher
    {
        public static string Find(string browser)
        {
            string relative;
            switch (browser)
            {
                case "Chrome": relative = @"Google\Chrome\Application\chrome.exe"; break;
                case "Edge": relative = @"Microsoft\Edge\Application\msedge.exe"; break;
                default: throw new ArgumentException("Hãy chọn Chrome hoặc Edge.");
            }
            var bases = new[] {
                Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            };
            return bases.Where(b => !string.IsNullOrWhiteSpace(b))
                .Select(b => Path.Combine(b, relative)).FirstOrDefault(File.Exists);
        }

        public static string ProfileDirectory(string dataDir, Profile profile)
        {
            Guid id;
            if (!Guid.TryParseExact(profile.Id, "N", out id))
                throw new ArgumentException("ID profile không hợp lệ.");
            if (profile.Browser != "Chrome" && profile.Browser != "Edge")
                throw new ArgumentException("Hãy chọn Chrome hoặc Edge.");
            return Path.Combine(dataDir, "browser", id.ToString("N"), profile.Browser);
        }

        public static ProcessStartInfo Prepare(string executable, string dataDir, Profile profile, string model)
        {
            string url = "https://higgsfield.ai/ai/video?model=genjutsu";
            if (model == "Genjutsu Lite") url += "-lite";
            else if (model != "Genjutsu") throw new ArgumentException("Model không hợp lệ.");
            string folder = ProfileDirectory(dataDir, profile);
            Directory.CreateDirectory(folder);
            return new ProcessStartInfo(executable, "--user-data-dir=\"" + folder + "\" --new-window " + url)
            {
                UseShellExecute = false
            };
        }

        public static void Open(string dataDir, Profile profile, string model)
        {
            string executable = Find(profile.Browser);
            if (executable == null)
                throw new InvalidOperationException("Máy chưa cài " + profile.Browser + ". Cài trình duyệt hoặc chọn trình duyệt khác trong tab Profiles.");
            using (Process.Start(Prepare(executable, dataDir, profile, model))) { }
        }
    }

    internal sealed class Dashboard : Form
    {
        private readonly WorkspaceStore store;
        private readonly Workspace state;
        private readonly Label message = new Label();
        private readonly ListBox profiles = new ListBox();
        private readonly TextBox name = new TextBox { MaxLength = 100 };
        private readonly TextBox tag = new TextBox { MaxLength = 100 };
        private readonly ComboBox browser = Choices("Chrome", "Edge");
        private readonly CheckBox showArchived = new CheckBox { Text = "Hiện profile đã ẩn", AutoSize = true };
        private readonly Button archive;
        private readonly TableLayoutPanel profileFields;
        private readonly ListBox drafts = new ListBox();
        private readonly TextBox title = new TextBox { MaxLength = 100 };
        private readonly TextBox prompt = new TextBox { Multiline = true, ScrollBars = ScrollBars.Vertical, MaxLength = 60000 };
        private readonly ComboBox assignment = Choices();
        private readonly ComboBox model = Choices("Genjutsu", "Genjutsu Lite");
        private readonly ComboBox status = Choices("Bản nháp", "Đang tạo video", "Đã ra video");
        private readonly ListBox media = new ListBox { AllowDrop = true, HorizontalScrollbar = true };
        private readonly TableLayoutPanel draftFields;
        private static readonly HashSet<string> MediaExtensions = new HashSet<string>(
            new[] { ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif", ".mp4", ".mov", ".webm", ".mkv" },
            StringComparer.OrdinalIgnoreCase);

        public Dashboard(WorkspaceStore store, Workspace state)
        {
            this.store = store;
            this.state = state;
            Text = "Higgsfield Video — Portable";
            Font = new Font("Segoe UI", 10);
            ClientSize = new Size(995, 690);
            MinimumSize = new Size(770, 570);
            StartPosition = FormStartPosition.CenterScreen;
            AutoScaleMode = AutoScaleMode.Dpi;

            var tabs = new TabControl { Dock = DockStyle.Fill, Padding = new Point(14, 7) };
            var profileTab = new TabPage("Profiles");
            var draftTab = new TabPage("Tạo Video");
            tabs.TabPages.AddRange(new[] { profileTab, draftTab });
            var profileLayout = Split(profileTab, profiles, Row(Action("Thêm profile", CreateProfile), showArchived));
            profileFields = Fields(profileLayout, new[] { 30F, 30F, 30F, 42F, 0F });
            Field(profileFields, 0, "Tên profile", name);
            Field(profileFields, 1, "Tag", tag);
            Field(profileFields, 2, "Trình duyệt", browser);
            archive = Action("Ẩn profile", ToggleArchive);
            Span(profileFields, 3, Row(Action("Lưu profile", SaveProfile), Action("Mở Chrome / Edge", OpenProfile), archive));
            Span(profileFields, 4, new Label {
                Text = "Đăng nhập trực tiếp trong trình duyệt. Mỗi profile giữ phiên riêng trên máy này.",
                AutoSize = true, Padding = new Padding(0, 12, 0, 0)
            });

            var draftLayout = Split(draftTab, drafts, Row(Action("Thêm thẻ", CreateDraft)));
            draftFields = Fields(draftLayout, new[] { 30F, 30F, 30F, 30F, 0F, 26F, 95F, 38F, 44F });
            Field(draftFields, 0, "Tên thẻ", title);
            Field(draftFields, 1, "Profile", assignment);
            Field(draftFields, 2, "Model", model);
            Field(draftFields, 3, "Trạng thái", status);
            Field(draftFields, 4, "Prompt", prompt);
            Span(draftFields, 5, new Label { Text = "Ảnh / video tham chiếu (kéo file vào danh sách)", AutoSize = true });
            Span(draftFields, 6, media);
            Span(draftFields, 7, Row(Action("Chọn tệp", ChooseMedia), Action("Sao chép đường dẫn", CopyMedia),
                Action("Gỡ tệp", RemoveMedia)));
            Span(draftFields, 8, Row(Action("Lưu thẻ", SaveDraft), Action("Sao chép prompt", CopyPrompt),
                Action("Tạo video", () => OpenDraft(false)), Action("Check Video", () => OpenDraft(true)),
                Action("Xóa thẻ", DeleteDraft)));
            media.DragEnter += (sender, args) => {
                if (args.Data.GetDataPresent(DataFormats.FileDrop)) args.Effect = DragDropEffects.Copy;
            };
            media.DragDrop += (sender, args) => Try(() => AddMedia((string[])args.Data.GetData(DataFormats.FileDrop)));
            AcceptButton = null;

            message.Dock = DockStyle.Bottom;
            message.Height = 48;
            message.Padding = new Padding(12, 6, 12, 6);
            message.AutoEllipsis = true;
            message.Text = "Thêm profile để mở Higgsfield và đăng nhập.";
            Controls.Add(tabs);
            Controls.Add(message);
            profiles.SelectedIndexChanged += (sender, args) => ShowProfile();
            drafts.SelectedIndexChanged += (sender, args) => ShowDraft();
            showArchived.CheckedChanged += (sender, args) => ListProfiles(profiles.SelectedItem as Profile);
            ListProfiles(null);
            ListDrafts(null);
        }

        private static ComboBox Choices(params string[] values)
        {
            var box = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList };
            box.Items.AddRange(values);
            if (box.Items.Count != 0) box.SelectedIndex = 0;
            return box;
        }

        private Button Action(string caption, Action run)
        {
            var button = new Button { Text = caption, AutoSize = true, Padding = new Padding(4, 0, 4, 0) };
            button.Click += (sender, args) => Try(run);
            return button;
        }

        private static FlowLayoutPanel Row(params Control[] controls)
        {
            var row = new FlowLayoutPanel { Dock = DockStyle.Fill, AutoScroll = true, WrapContents = false, Margin = Padding.Empty };
            row.Controls.AddRange(controls);
            return row;
        }

        private static Panel Split(TabPage page, ListBox list, Control toolbar)
        {
            var layout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, Padding = new Padding(10) };
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 255));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var left = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 2 };
            left.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            left.RowStyles.Add(new RowStyle(SizeType.Absolute, 42));
            list.Dock = DockStyle.Fill;
            list.IntegralHeight = false;
            list.HorizontalScrollbar = true;
            left.Controls.Add(list, 0, 0);
            left.Controls.Add(toolbar, 0, 1);
            var details = new Panel { Dock = DockStyle.Fill, Padding = new Padding(10, 0, 0, 0) };
            layout.Controls.Add(left, 0, 0);
            layout.Controls.Add(details, 1, 0);
            page.Controls.Add(layout);
            return details;
        }

        private static TableLayoutPanel Fields(Panel parent, float[] heights)
        {
            var result = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = heights.Length };
            result.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 96));
            result.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            foreach (float height in heights)
                result.RowStyles.Add(new RowStyle(height == 0 ? SizeType.Percent : SizeType.Absolute, height == 0 ? 100 : height));
            parent.Controls.Add(result);
            return result;
        }

        private static void Field(TableLayoutPanel panel, int row, string label, Control field)
        {
            panel.Controls.Add(new Label { Text = label, Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleLeft }, 0, row);
            field.Dock = DockStyle.Fill;
            panel.Controls.Add(field, 1, row);
        }

        private static void Span(TableLayoutPanel panel, int row, Control field)
        {
            field.Dock = DockStyle.Fill;
            panel.Controls.Add(field, 0, row);
            panel.SetColumnSpan(field, 2);
        }

        private void Try(Action run)
        {
            try { run(); }
            catch (Exception error)
            {
                MessageBox.Show(this, error.Message, "Higgsfield Video", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }

        private void ListProfiles(Profile selected)
        {
            profiles.Items.Clear();
            foreach (var profile in state.Profiles.Where(p => !p.Archived || showArchived.Checked))
                profiles.Items.Add(profile);
            profiles.SelectedItem = selected;
            if (profiles.SelectedIndex < 0 && profiles.Items.Count > 0) profiles.SelectedIndex = 0;
            ShowProfile();
            var assigned = assignment.SelectedItem as Profile ?? AssignmentOf(drafts.SelectedItem as Draft);
            ListAssignments(assigned == null ? null : assigned.Id);
        }

        private Profile AssignmentOf(Draft draft)
        {
            return draft == null ? null : state.Profiles.FirstOrDefault(p => p.Id == draft.ProfileId);
        }

        private void ListAssignments(string id)
        {
            assignment.Items.Clear();
            foreach (var p in state.Profiles.Where(p => !p.Archived)) assignment.Items.Add(p);
            if (!string.IsNullOrEmpty(id))
                assignment.SelectedItem = state.Profiles.FirstOrDefault(p => p.Id == id);
        }

        private void ShowProfile()
        {
            var p = profiles.SelectedItem as Profile;
            profileFields.Enabled = p != null;
            name.Text = p == null ? "" : p.Name;
            tag.Text = p == null ? "" : p.Tag;
            browser.SelectedItem = p == null ? "Chrome" : p.Browser;
            archive.Text = p != null && p.Archived ? "Khôi phục profile" : "Ẩn profile";
        }

        private void CreateProfile()
        {
            var p = new Profile { Browser = BrowserLauncher.Find("Chrome") != null ? "Chrome" : "Edge" };
            state.Profiles.Add(p);
            store.Save(state);
            ListProfiles(p);
            name.Focus();
            name.SelectAll();
        }

        private void SaveProfile()
        {
            var p = profiles.SelectedItem as Profile;
            if (p == null) return;
            if (string.IsNullOrWhiteSpace(name.Text)) throw new InvalidOperationException("Nhập tên profile.");
            p.Name = name.Text.Trim();
            p.Tag = tag.Text.Trim();
            p.Browser = (string)browser.SelectedItem;
            store.Save(state);
            ListProfiles(p);
            message.Text = "Đã lưu profile " + p.Name + ".";
        }

        private void ToggleArchive()
        {
            var p = profiles.SelectedItem as Profile;
            if (p == null) return;
            p.Archived = !p.Archived;
            store.Save(state);
            ListProfiles(p);
        }

        private void OpenProfile()
        {
            var p = profiles.SelectedItem as Profile;
            if (p == null || p.Archived) return;
            SaveProfile();
            BrowserLauncher.Open(store.DataDir, p, "Genjutsu");
            message.Text = "Đăng nhập trong cửa sổ trình duyệt của " + p.Name + ".";
        }

        private void ListDrafts(Draft selected)
        {
            drafts.Items.Clear();
            foreach (var draft in state.Drafts) drafts.Items.Add(draft);
            drafts.SelectedItem = selected;
            if (drafts.SelectedIndex < 0 && drafts.Items.Count > 0) drafts.SelectedIndex = 0;
            ShowDraft();
        }

        private void ShowDraft()
        {
            var draft = drafts.SelectedItem as Draft;
            draftFields.Enabled = draft != null;
            title.Text = draft == null ? "" : draft.Title;
            prompt.Text = draft == null ? "" : draft.Prompt;
            model.SelectedItem = draft == null ? "Genjutsu" : draft.Model;
            status.SelectedItem = draft == null ? "Bản nháp" : draft.Status;
            ListAssignments(draft == null ? null : draft.ProfileId);
            media.Items.Clear();
            if (draft != null) media.Items.AddRange(draft.Media.ToArray());
        }

        private void CreateDraft()
        {
            var draft = new Draft();
            var activeProfiles = state.Profiles.Where(p => !p.Archived).ToList();
            if (activeProfiles.Count == 1) draft.ProfileId = activeProfiles[0].Id;
            state.Drafts.Add(draft);
            store.Save(state);
            ListDrafts(draft);
            title.Focus();
            title.SelectAll();
        }

        private void SaveDraft()
        {
            var draft = drafts.SelectedItem as Draft;
            if (draft == null) return;
            draft.Title = string.IsNullOrWhiteSpace(title.Text) ? "Video mới" : title.Text.Trim();
            var p = assignment.SelectedItem as Profile;
            draft.ProfileId = p == null ? "" : p.Id;
            draft.Model = (string)model.SelectedItem;
            draft.Status = (string)status.SelectedItem;
            draft.Prompt = prompt.Text;
            draft.Media = media.Items.Cast<string>().ToList();
            store.Save(state);
            ListDrafts(draft);
            message.Text = "Đã lưu thẻ video.";
        }

        private void DeleteDraft()
        {
            var draft = drafts.SelectedItem as Draft;
            if (draft == null || MessageBox.Show(this, "Xóa thẻ \"" + draft.Title + "\"?", "Xóa thẻ video",
                MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
            state.Drafts.Remove(draft);
            store.Save(state);
            ListDrafts(null);
        }

        private void OpenDraft(bool check)
        {
            var p = assignment.SelectedItem as Profile;
            if (p == null) throw new InvalidOperationException("Chọn profile cho thẻ video.");
            SaveDraft();
            BrowserLauncher.Open(store.DataDir, p, (string)model.SelectedItem);
            message.Text = check ? "Trong Higgsfield, chọn History để kiểm tra kết quả."
                : "Trong Higgsfield, dán prompt, chọn tệp tham chiếu và bấm tạo video.";
        }

        private void ChooseMedia()
        {
            using (var dialog = new OpenFileDialog {
                Multiselect = true,
                Filter = "Ảnh và video|*.jpg;*.jpeg;*.png;*.webp;*.gif;*.bmp;*.avif;*.mp4;*.mov;*.webm;*.mkv",
                Title = "Chọn ảnh hoặc video tham chiếu"
            })
                if (dialog.ShowDialog(this) == DialogResult.OK) AddMedia(dialog.FileNames);
        }

        private void AddMedia(IEnumerable<string> files)
        {
            int count = 0;
            foreach (string file in files)
            {
                if (!File.Exists(file) || !MediaExtensions.Contains(Path.GetExtension(file))) continue;
                if (media.Items.Cast<string>().Contains(file, StringComparer.OrdinalIgnoreCase)) continue;
                media.Items.Add(file);
                count++;
            }
            message.Text = count == 0 ? "Chọn tệp ảnh hoặc video mới." : "Đã thêm " + count + " tệp tham chiếu. Bấm Lưu thẻ để lưu danh sách.";
        }

        private void RemoveMedia()
        {
            if (media.SelectedIndex >= 0) media.Items.RemoveAt(media.SelectedIndex);
        }

        private void CopyMedia()
        {
            var selected = media.SelectedItem as string;
            if (selected == null) throw new InvalidOperationException("Chọn một tệp trong danh sách.");
            Clipboard.SetText(selected);
            message.Text = "Đã sao chép đường dẫn tệp.";
        }

        private void CopyPrompt()
        {
            if (prompt.TextLength == 0) return;
            Clipboard.SetText(prompt.Text);
            message.Text = "Đã sao chép prompt.";
        }
    }

    internal static class Program
    {
        [STAThread]
        public static int Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            var store = new WorkspaceStore(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "data"));
            try
            {
                Directory.CreateDirectory(store.DataDir);
                FileStream instance;
                try
                {
                    instance = new FileStream(Path.Combine(store.DataDir, "run.lock"), FileMode.OpenOrCreate,
                        FileAccess.ReadWrite, FileShare.None);
                }
                catch (IOException)
                {
                    MessageBox.Show("Tool đang chạy hoặc thư mục data bị khóa.", "Higgsfield Video");
                    return 1;
                }
                using (instance)
                using (var form = new Dashboard(store, store.Load()))
                    Application.Run(form);
                return 0;
            }
            catch (Exception error)
            {
                MessageBox.Show(error.Message, "Không mở được Higgsfield Video",
                    MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
        }
    }
}
