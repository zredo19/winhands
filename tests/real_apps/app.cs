// A small desktop app for tests/test_real_apps.py: text fields, a UI thread that can be blocked, and two kinds of drag.
// usage: app.exe <folder> <title>. It writes what happens to <folder>\app.log and obeys <folder>\app.cmd.
using System;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

class App : Form {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr CreateWindowExW(int ex, string cls, string text, int style, int x, int y, int w, int h, IntPtr parent, IntPtr id, IntPtr inst, IntPtr p);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern IntPtr SetFocus(IntPtr h);

    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();  // its coordinates are those of the screen

    static string dir;
    IntPtr native;
    TextBox field = new TextBox(), notes = new TextBox();
    RichTextBox rich = new RichTextBox();
    ListView files = new ListView();
    Panel target = new Panel(), board = new Panel(), bin = new Panel();
    Label chip = new Label();
    Button ping = new Button();
    Point grab; bool dragging;

    static void Log(string s) { lock (typeof(App)) File.AppendAllText(Path.Combine(dir, "app.log"), s + "\n", new UTF8Encoding(false)); }
    static string Esc(string s) { return s.Replace("\\", "\\\\").Replace("\r", "").Replace("\n", "\\n"); }

    void Put(Control c, string name, int x, int y, int w, int h) {
        c.Name = c.AccessibleName = name; c.SetBounds(x, y, w, h); Controls.Add(c);
    }

    App(string title) {
        Text = title; StartPosition = FormStartPosition.Manual; SetBounds(60, 60, 640, 560);
        Put(field, "field", 10, 10, 280, 24);
        notes.Multiline = true; notes.AcceptsReturn = true; Put(notes, "notes", 10, 80, 280, 80);
        Put(rich, "rich", 10, 170, 280, 80);
        files.View = View.List; files.Items.Add("one.txt"); files.Items.Add("two.txt"); Put(files, "files", 320, 10, 280, 100);
        target.BackColor = Color.LightGreen; target.AllowDrop = true; Put(target, "target", 320, 130, 280, 120);
        board.BackColor = Color.LightGray; Put(board, "board", 10, 270, 590, 150);
        chip.Text = "chip"; chip.BackColor = Color.Orange; chip.SetBounds(10, 10, 60, 30); board.Controls.Add(chip);
        bin.BackColor = Color.Pink; bin.SetBounds(450, 20, 120, 110); board.Controls.Add(bin);
        ping.Text = "Ping"; Put(ping, "Ping", 10, 440, 100, 30);
        ping.Click += delegate { Log("ping"); };

        // OLE drag from a list view, as Explorer does it
        files.ItemDrag += delegate(object s, ItemDragEventArgs e) {
            string f = Path.Combine(dir, ((ListViewItem)e.Item).Text);
            Log("ole start");
            var r = files.DoDragDrop(new DataObject(DataFormats.FileDrop, new[] { f }), DragDropEffects.Move);
            Log("ole end " + r + " buttons=" + Control.MouseButtons + " capture=" + files.Capture);
        };
        files.QueryContinueDrag += delegate(object s, QueryContinueDragEventArgs e) {
            if (e.Action != DragAction.Continue) Log("ole " + e.Action + " esc=" + e.EscapePressed + " keys=" + e.KeyState);
        };
        target.DragEnter += delegate(object s, DragEventArgs e) { e.Effect = DragDropEffects.Move; Log("ole over"); };
        target.DragDrop += delegate(object s, DragEventArgs e) { Log("ole DROPPED"); };

        // a drag made by the app itself with the mouse capture, as boards and editors do it
        chip.MouseDown += delegate(object s, MouseEventArgs e) { grab = e.Location; dragging = true; Log("own start"); };
        chip.MouseMove += delegate(object s, MouseEventArgs e) {
            if (dragging) chip.Location = new Point(chip.Left + e.X - grab.X, chip.Top + e.Y - grab.Y);
        };
        chip.MouseUp += delegate(object s, MouseEventArgs e) {
            if (!dragging) return;
            dragging = false;
            var p = new Point(chip.Left + e.X, chip.Top + e.Y);
            bool hit = bin.Bounds.Contains(p), inside = board.ClientRectangle.Contains(p);
            if (!inside) chip.Location = new Point(10, 10);
            Log("own end " + (hit ? "DROPPED IN BIN" : inside ? "DROPPED ON BOARD" : "outside") + " capture=" + chip.Capture);
        };
        chip.Click += delegate { Log("chip click"); };
    }

    protected override void OnShown(EventArgs e) {
        base.OnShown(e);
        native = CreateWindowExW(0x200, "Edit", "", 0x50010080, 10, 44, 280, 24, Handle, (IntPtr)77, IntPtr.Zero, IntPtr.Zero);
        var t = new Thread(Commands); t.IsBackground = true; t.Start();
        Tell("ready");
    }

    void Tell(string what) {
        var c = Cursor.Position;
        Log(what + " " + (long)native + " " + Pos(files) + " " + Pos(target) + " " + Pos(chip) + " " + Pos(bin) + " " + Pos(ping) + " " + c.X + "," + c.Y);
    }

    static string Pos(Control c) { var r = c.RectangleToScreen(c.ClientRectangle); return r.X + "," + r.Y + "," + r.Right + "," + r.Bottom; }

    void Commands() {
        string f = Path.Combine(dir, "app.cmd");
        while (true) {
            Thread.Sleep(5);
            string c;
            try { if (!File.Exists(f)) continue; c = File.ReadAllText(f); File.Delete(f); } catch (IOException) { continue; }
            string[] a = c.Split(' ');
            BeginInvoke((Action)delegate {
                if (a[0] == "busy") { Log("busy"); Thread.Sleep(int.Parse(a[1])); Log("free"); }
                if (a[0] == "focus") { SetFocus(a[1] == "native" ? native : Controls[a[1]].Handle);  // (Focus() does nothing in a station without a screen)
                    Log("focused"); }
                if (a[0] == "home") { chip.Location = new Point(10, 10); SetBounds(60, 60, Width, Height); Tell("home"); }
                if (a[0] == "under") {  // put the drop target under the mouse cursor, which nobody moves
                    var c1 = target.PointToScreen(new Point(target.Width / 2, target.Height / 2));
                    Left += Cursor.Position.X - c1.X; Top += Cursor.Position.Y - c1.Y; Tell("under");
                }
                if (a[0] == "clear") { foreach (var b in new TextBoxBase[] { field, notes, rich }) b.Clear(); SetWindowText(native, ""); Log("cleared"); }
                if (a[0] == "read") {
                    var s = new StringBuilder(4000); GetWindowTextW(native, s, 4000);
                    Log("text native=" + Esc(s.ToString()));
                    foreach (var b in new TextBoxBase[] { field, notes, rich }) Log("text " + b.Name + "=" + Esc(b.Text));
                    Log("chip " + chip.Left + "," + chip.Top + " capture=" + (chip.Capture || files.Capture || Capture));
                    Log("read");
                }
            });
        }
    }
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern bool SetWindowText(IntPtr h, string s);

    [STAThread] static void Main(string[] a) { SetProcessDPIAware(); dir = a[0]; Application.EnableVisualStyles(); Application.Run(new App(a[1])); }
}
