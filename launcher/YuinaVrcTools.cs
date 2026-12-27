// 起動用の exe(doc_v2/build/01_packaging.md §2・§7.3)。
//
//   YuinaVrcTools.exe                                   本体を起動する
//   YuinaVrcTools.exe --apply-update --wait-pid <pid>   本体の終了を待ち、app.new を app へ入れ替えて起動する
//   YuinaVrcTools.exe --wait-pid <pid>                  本体の終了を待ち、そのまま起動し直す
//
// 起動のたびに app と base がそろっているかを確かめ、入れ替えの途中で止まっていれば前の版へ戻す。
// 土台(base)の一部として大きい更新でだけ入れ替わるので、判断はなるべく本体(core/updater.py)に置き、ここは小さく保つ。
// .NET Framework 4.8(Windows に標準で入っている)だけで動く。C# 5 の範囲で書く。
using System;
using System.Diagnostics;
using System.IO;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

static class Launcher
{
    const string CoreMutex = @"Global\YuinaVrcTools_SingleInstance";      // core/winproc.py の MUTEX_NAME
    const string LauncherMutex = @"Global\YuinaVrcTools_Launcher";
    const int WaitCoreMs = 30000;

    static string root;

    // 開発用のアプリか(core/__init__.py の DEV_MARK)
    static bool Dev { get { return File.Exists(At("dev-edition.txt")); } }

    static string At(string name) { return Path.Combine(root, name); }

    [STAThread]
    static int Main(string[] args)
    {
        root = AppDomain.CurrentDomain.BaseDirectory;
        bool apply = false;
        int pid = 0;
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--apply-update") apply = true;
            else if (args[i] == "--wait-pid" && i + 1 < args.Length) int.TryParse(args[++i], out pid);
        }
        using (var only = new Mutex(false, LauncherMutex))
        {
            bool mine;
            try { mine = only.WaitOne(60000); } catch (AbandonedMutexException) { mine = true; }
            if (!mine)
            {
                // インストーラーが入れ替えている途中(installer/setup.iss が同じ Mutex を持つ)
                Tell("更新しています。1分ほど待ってから、もう一度起動してください。",
                     "An update is in progress. Wait a minute, then start the app again.", MessageBoxIcon.Information);
                return 1;
            }
            try
            {
                bool gone = WaitForExit(pid);
                // 本体が動いている間は触らない(更新の展開中かもしれない)。起動だけして、前面に出すのは本体に任せる
                if (gone && !CoreRunning())
                {
                    try
                    {
                        if (apply) Swap();
                        Recover();
                    }
                    catch (Exception e) { Log(e.ToString()); }
                }
                return Start();
            }
            finally { only.ReleaseMutex(); }
        }
    }

    static bool WaitForExit(int pid)
    {
        if (pid <= 0) return true;
        try
        {
            using (var p = Process.GetProcessById(pid)) return p.WaitForExit(WaitCoreMs);
        }
        catch (ArgumentException) { return true; }          // もう終わっている
        catch (Exception e) { Log(e.Message); return false; }
    }

    static bool CoreRunning()
    {
        try
        {
            Mutex m;
            if (!Mutex.TryOpenExisting(CoreMutex, out m)) return false;
            m.Dispose();
            return true;
        }
        catch (UnauthorizedAccessException) { return true; }
    }

    // ---- 入れ替え ----
    static void Swap()
    {
        if (!Directory.Exists(At("app.new"))) return;
        if (BaseId(At(@"app.new\version.json")) != BaseId(At(@"base\base.json")))
        {
            Log("app.new needs another base; not applied");
            return;
        }
        if (Directory.Exists(At("app.old"))) Delete("app.old");
        Move("app", "app.old");
        try { Move("app.new", "app"); }
        catch (Exception)
        {
            if (!Directory.Exists(At("app"))) Move("app.old", "app");
            throw;
        }
    }

    // そろっていなければ残っている .old をすべて戻す。そろっていれば残りものを片付ける
    static void Recover()
    {
        string[] names = { "app", "base" };
        if (!Complete())
        {
            foreach (string n in names)
            {
                if (!Directory.Exists(At(n + ".old"))) continue;
                if (Directory.Exists(At(n))) { Delete(n + ".new"); Move(n, n + ".new"); }
                Move(n + ".old", n);
                Log("restored " + n);
            }
        }
        if (!Complete()) return;
        foreach (string n in names)
        {
            try { Delete(n + ".new"); Delete(n + ".old"); }
            catch (Exception e) { Log(e.Message); }          // 掴まれていれば次の起動で消す
        }
    }

    static bool Complete()
    {
        return File.Exists(At(@"app\core\main.py")) && File.Exists(At(@"base\runtime\python\pythonw.exe"))
            && BaseId(At(@"app\version.json")) == BaseId(At(@"base\base.json"));
    }

    static string BaseId(string file)
    {
        try
        {
            Match m = Regex.Match(File.ReadAllText(file), "\"base\"\\s*:\\s*\"([^\"]*)\"");
            return m.Success ? m.Groups[1].Value : "";
        }
        catch (IOException) { return ""; }
    }

    // ウイルス対策ソフトなどが一時的に掴んでいることがあるので、しばらく試し直す
    static void Move(string from, string to)
    {
        for (int i = 0; ; i++)
        {
            try { Directory.Move(At(from), At(to)); return; }
            catch (Exception e)
            {
                if (i >= 20 || !(e is IOException || e is UnauthorizedAccessException)) throw;
                Thread.Sleep(250);
            }
        }
    }

    static void Delete(string name)
    {
        if (Directory.Exists(At(name))) Directory.Delete(At(name), true);
    }

    // ---- 起動 ----
    static int Start()
    {
        var info = new ProcessStartInfo(At(@"base\runtime\python\pythonw.exe"),
            "-E -s \"" + At(@"app\core\main.py") + "\"");       // 利用者の PC の Python の設定やパッケージを混ぜない
        info.WorkingDirectory = root;                        // app の中にすると、次の入れ替えで名前を変えられない
        info.UseShellExecute = false;
        try
        {
            Process.Start(info).Dispose();
            return 0;
        }
        catch (Exception e)
        {
            Log(e.ToString());
            Tell("起動できませんでした。インストーラーで入れ直してください。",
                 "Could not start. Please reinstall the app.", MessageBoxIcon.Error);
            return 1;
        }
    }

    static void Tell(string ja, string en, MessageBoxIcon icon)
    {
        bool japanese = System.Globalization.CultureInfo.CurrentUICulture.TwoLetterISOLanguageName == "ja";
        MessageBox.Show(japanese ? ja : en, Dev ? "Yuina VRC tools (Dev)" : "Yuina VRC tools", MessageBoxButtons.OK, icon);
    }

    static void Log(string text)
    {
        try
        {
            string home = Environment.GetEnvironmentVariable("YUINA_VRC_TOOLS_HOME");      // core/paths.py と同じ
            string dir = string.IsNullOrEmpty(home)
                ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                               Dev ? @"YuinaVrcTools-Dev\logs" : @"YuinaVrcTools\logs")
                : Path.Combine(home, @"local\logs");
            Directory.CreateDirectory(dir);
            string file = Path.Combine(dir, "launcher.log");
            if (File.Exists(file) && new FileInfo(file).Length > 200000) File.Delete(file);
            File.AppendAllText(file, DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss ") + text + Environment.NewLine);
        }
        catch (Exception) { }
    }
}
