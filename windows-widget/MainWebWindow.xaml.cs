using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Media;
using Microsoft.Web.WebView2.Core;
using WinForms = System.Windows.Forms;

namespace YajiMeeting;

public enum MainWindowMode
{
    Full,
    Companion
}

public partial class MainWebWindow : Window
{
    private readonly ServiceManager _manager;
    private NativeAudioCapturer _audioCapturer = new();

    private MainWindowMode _layoutMode = MainWindowMode.Full;
    private bool _isPinned;
    private bool _webViewReady;
    private bool _isClosingForQuit;
    private string? _pendingUrl;

    public MainWebWindow(ServiceManager manager)
    {
        InitializeComponent();
        _manager = manager;

        SourceInitialized += (_, _) =>
        {
            var isDark = NativeInterop.IsSystemDarkTheme();
            NativeInterop.ApplyRoundedCorners(this, isDark);
            ApplyThemeChrome(isDark);
        };
        SizeChanged += OnWindowSizeChanged;
        StateChanged += (_, _) => SyncWindowStateToWeb();
        Closing += OnWindowClosing;
    }

    private void ApplyThemeChrome(bool isDark)
    {
        var bg = isDark
            ? System.Windows.Media.Color.FromRgb(18, 18, 22)
            : System.Windows.Media.Color.FromRgb(246, 247, 249);
        var border = isDark
            ? System.Windows.Media.Color.FromArgb(46, 255, 255, 255)
            : System.Windows.Media.Color.FromArgb(34, 0, 0, 0);
        Background = new SolidColorBrush(bg);
        RootBorder.Background = new SolidColorBrush(bg);
        RootBorder.BorderBrush = new SolidColorBrush(border);
    }

    public async Task EnsureInitializedAsync()
    {
        if (_webViewReady) return;

        var userDataDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "YajiMeeting",
            "WebView2"
        );
        Directory.CreateDirectory(userDataDir);

        var env = await CoreWebView2Environment.CreateAsync(null, userDataDir);
        await WebView.EnsureCoreWebView2Async(env);

        var core = WebView.CoreWebView2;
        core.Settings.IsStatusBarEnabled = false;
        core.Settings.AreDefaultContextMenusEnabled = true;
        core.Settings.AreDevToolsEnabled = true;
        core.Settings.IsWebMessageEnabled = true;

        // Inject unified cross-platform bridge flags before any page script executes
        await core.AddScriptToExecuteOnDocumentCreatedAsync(
            "window.__tingjiNativeAudio = true; window.__tingjiFrameless = true; window.__yajiPlatform = 'win';"
        );

        core.WebMessageReceived += OnWebMessageReceived;
        core.NavigationStarting += OnNavigationStarting;
        core.NavigationCompleted += OnNavigationCompleted;
        core.NewWindowRequested += OnNewWindowRequested;
        core.PermissionRequested += OnPermissionRequested;

        _webViewReady = true;
    }

    public async void Open(string url, MainWindowMode? preferredMode = null)
    {
        bool firstOpen = !IsVisible;
        if (!IsVisible)
        {
            Show();
        }
        if (WindowState == WindowState.Minimized)
        {
            WindowState = WindowState.Normal;
        }

        if (preferredMode.HasValue)
        {
            ApplyLayoutMode(preferredMode.Value);
        }
        else if (firstOpen)
        {
            ApplyLayoutMode(url.Contains("/live", StringComparison.OrdinalIgnoreCase)
                ? MainWindowMode.Companion
                : MainWindowMode.Full);
        }

        Activate();

        try
        {
            await EnsureInitializedAsync();
        }
        catch (Exception ex)
        {
            System.Windows.MessageBox.Show(
                $"无法初始化 WebView2 运行时：{ex.Message}\n\n请安装 Microsoft Edge WebView2 Runtime 后重试。",
                "伢记",
                MessageBoxButton.OK,
                MessageBoxImage.Warning
            );
            return;
        }

        if (_manager.State.IsRunning)
        {
            bool wantsAutoLive = url.Contains("/live", StringComparison.OrdinalIgnoreCase)
                && url.Contains("autostart=1", StringComparison.OrdinalIgnoreCase);
            var curSource = WebView.CoreWebView2?.Source ?? "";
            if (wantsAutoLive && curSource.Contains("/live", StringComparison.OrdinalIgnoreCase))
            {
                try
                {
                    var raw = await WebView.CoreWebView2!.ExecuteScriptAsync(
                        "window.__yajiTriggerAutoStart ? window.__yajiTriggerAutoStart() : 'reload'"
                    );
                    if (raw is "\"already_recording\"" or "\"started\"")
                    {
                        return;
                    }
                }
                catch { }
            }
            NavigateTo(url);
        } else {
            _pendingUrl = url;
            ShowStartingPlaceholder();
            _manager.StartService(() =>
            {
                Dispatcher.Invoke(() =>
                {
                    if (_pendingUrl != null)
                    {
                        var target = _pendingUrl;
                        _pendingUrl = null;
                        NavigateTo(target);
                    }
                });
            });
        }
    }

    public void ApplyLayoutMode(MainWindowMode mode)
    {
        _layoutMode = mode;
        if (WindowState == WindowState.Maximized)
        {
            WindowState = WindowState.Normal;
        }

        var workArea = SystemParameters.WorkArea;
        if (mode == MainWindowMode.Companion)
        {
            double w = Math.Min(396, Math.Max(360, workArea.Width - 24));
            double pad = 12;
            double h = Math.Max(520, workArea.Height - pad * 2);
            Width = w;
            Height = h;
            Left = workArea.Right - w - pad;
            Top = workArea.Top + pad;
            _isPinned = true;
            Title = "伢记 · 会议伴生";
        }
        else
        {
            double w = Math.Min(1220, Math.Max(360, workArea.Width - 48));
            double h = Math.Min(820, Math.Max(520, workArea.Height - 48));
            Width = w;
            Height = h;
            Left = workArea.Left + (workArea.Width - w) / 2;
            Top = workArea.Top + (workArea.Height - h) / 2;
            _isPinned = false;
            Title = "伢记 · 小伢儿的会议助手";
        }

        Topmost = _isPinned;
        SyncWindowStateToWeb();
    }

    public void ToggleLayoutMode()
    {
        ApplyLayoutMode(_layoutMode == MainWindowMode.Companion ? MainWindowMode.Full : MainWindowMode.Companion);
    }

    public void TogglePin()
    {
        _isPinned = !_isPinned;
        Topmost = _isPinned;
        SyncWindowStateToWeb();
    }

    public void ToggleMaximize()
    {
        WindowState = WindowState == WindowState.Maximized ? WindowState.Normal : WindowState.Maximized;
        SyncWindowStateToWeb();
    }

    public void CloseForQuit()
    {
        _isClosingForQuit = true;
        _audioCapturer.Dispose();
        if (IsVisible) Close();
    }

    private void NavigateTo(string url)
    {
        if (!_webViewReady) return;
        try
        {
            WebView.CoreWebView2.Navigate(url);
        }
        catch { }
    }

    private void ShowStartingPlaceholder()
    {
        if (!_webViewReady) return;
        const string html = """
        <!doctype html>
        <html lang="zh-CN">
        <head>
          <meta charset="utf-8" />
          <style>
            :root { color-scheme: light dark; }
            body {
              margin: 0; height: 100vh; display: flex; flex-direction: column;
              align-items: center; justify-content: center; gap: 14px;
              font-family: "Segoe UI", "Microsoft YaHei UI", sans-serif;
              background: #f6f7f9; color: #444;
            }
            @media (prefers-color-scheme: dark) { body { background: #121216; color: #ccc; } }
            .spinner {
              width: 30px; height: 30px; border-radius: 50%;
              border: 3px solid rgba(40, 130, 245, 0.22);
              border-top-color: #2882f5;
              animation: spin 0.85s linear infinite;
            }
            @keyframes spin { to { transform: rotate(360deg); } }
            .title { font-size: 15px; font-weight: 600; }
            .sub { font-size: 12.5px; opacity: 0.72; }
          </style>
        </head>
        <body>
          <div class="spinner"></div>
          <div class="title">正在启动本机伢记服务…</div>
          <div class="sub">全程本地运行，不依赖在线网站</div>
        </body>
        </html>
        """;
        WebView.CoreWebView2.NavigateToString(html);
    }

    private void ShowDisconnectedPlaceholder()
    {
        if (!_webViewReady) return;
        const string html = """
        <!doctype html>
        <html lang="zh-CN">
        <head>
          <meta charset="utf-8" />
          <style>
            :root { color-scheme: light dark; }
            body {
              margin: 0; height: 100vh; display: flex; flex-direction: column;
              align-items: center; justify-content: center; gap: 12px;
              font-family: "Segoe UI", "Microsoft YaHei UI", sans-serif;
              background: #f6f7f9; color: #555;
            }
            @media (prefers-color-scheme: dark) { body { background: #121216; color: #ccc; } }
            .title { font-size: 16px; font-weight: 600; }
            .desc { font-size: 13px; opacity: 0.78; max-width: 420px; text-align: center; }
          </style>
        </head>
        <body>
          <div class="title">本地伢记服务未连接</div>
          <div class="desc">请点击桌面小组件重新启动服务，或按 F5 刷新页面。</div>
        </body>
        </html>
        """;
        WebView.CoreWebView2.NavigateToString(html);
    }

    private void SyncWindowStateToWeb()
    {
        if (!_webViewReady || WebView.CoreWebView2 == null) return;
        var modeStr = _layoutMode == MainWindowMode.Companion ? "companion" : "full";
        var pinStr = _isPinned ? "true" : "false";
        var maxStr = WindowState == WindowState.Maximized ? "true" : "false";
        var script =
            $"window.__tingjiWindowState = {{ mode: '{modeStr}', pinned: {pinStr}, maximized: {maxStr} }}; " +
            "window.__onTingjiWindowState && window.__onTingjiWindowState(window.__tingjiWindowState);";
        _ = WebView.CoreWebView2.ExecuteScriptAsync(script);
    }

    private bool IsAllowedBridgeOrigin(string? sourceUrl)
    {
        if (string.IsNullOrWhiteSpace(sourceUrl)) return false;
        if (!Uri.TryCreate(sourceUrl, UriKind.Absolute, out var uri)) return false;
        var host = uri.Host.ToLowerInvariant();
        var openHost = _manager.Endpoint.OpenHost.ToLowerInvariant();
        return host is "localhost" or "127.0.0.1" || host == openHost;
    }

    private void OnWebMessageReceived(object? sender, CoreWebView2WebMessageReceivedEventArgs e)
    {
        // Security: only accept bridge commands from our local Yaji backend origin
        if (!IsAllowedBridgeOrigin(e.Source)) return;

        try
        {
            using var doc = JsonDocument.Parse(e.WebMessageAsJson);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object) return;

            var channel = root.TryGetProperty("channel", out var chProp) ? chProp.GetString() : null;
            var action = root.TryGetProperty("action", out var actProp) ? actProp.GetString() : null;
            if (string.IsNullOrEmpty(action)) return;

            if (channel == "window")
            {
                HandleWindowAction(action);
                return;
            }

            if (channel == "audio")
            {
                HandleAudioAction(action, root);
            }
        }
        catch
        {
            // Ignore malformed messages
        }
    }

    private void HandleWindowAction(string action)
    {
        switch (action)
        {
            case "startDrag":
                if (WindowState == WindowState.Maximized)
                {
                    WindowState = WindowState.Normal;
                }
                NativeInterop.BeginWindowDrag(this);
                break;
            case "doubleClickTitlebar":
            case "toggleMaximize":
                ToggleMaximize();
                break;
            case "minimize":
                WindowState = WindowState.Minimized;
                break;
            case "close":
                _audioCapturer.Stop();
                Hide();
                break;
            case "toggleMode":
                ToggleLayoutMode();
                break;
            case "togglePin":
                TogglePin();
                break;
            case "syncState":
                SyncWindowStateToWeb();
                break;
        }
    }

    private void HandleAudioAction(string action, JsonElement root)
    {
        if (action == "start")
        {
            var modeStr = root.TryGetProperty("mode", out var mp) ? mp.GetString() : "both";
            var mode = NativeAudioCapturer.ParseMode(modeStr);
            int attemptId = root.TryGetProperty("attemptId", out var ap) && ap.TryGetInt32(out int parsed) ? parsed : 0;

            // 暂停前的 WASAPI 回调可能仍在排队，续录不复用旧缓冲。
            _audioCapturer.Dispose();
            _audioCapturer = new NativeAudioCapturer();
            _audioCapturer.Start(
                mode,
                onChunk: (pcmBytes, sysPeak, micPeak) =>
                {
                    var b64 = Convert.ToBase64String(pcmBytes);
                    var sp = sysPeak.ToString("0.000", CultureInfo.InvariantCulture);
                    var mpVal = micPeak.ToString("0.000", CultureInfo.InvariantCulture);
                    Dispatcher.BeginInvoke(() =>
                    {
                        if (!_webViewReady || WebView.CoreWebView2 == null) return;
                        _ = WebView.CoreWebView2.ExecuteScriptAsync(
                            $"window.__onNativeAudioChunk && window.__onNativeAudioChunk('{b64}', {sp}, {mpVal}, {attemptId});"
                        );
                    });
                },
                onError: (errMsg, needsPerm) =>
                {
                    var lit = JsonSerializer.Serialize(errMsg);
                    var permFlag = needsPerm ? "true" : "false";
                    Dispatcher.BeginInvoke(() =>
                    {
                        if (!_webViewReady || WebView.CoreWebView2 == null) return;
                        _ = WebView.CoreWebView2.ExecuteScriptAsync(
                            $"window.__onNativeAudioError && window.__onNativeAudioError({lit}, {permFlag}, {attemptId});"
                        );
                    });
                },
                onStarted: () =>
                {
                    var wire = NativeAudioCapturer.ModeToWire(mode);
                    Dispatcher.BeginInvoke(() =>
                    {
                        if (!_webViewReady || WebView.CoreWebView2 == null) return;
                        _ = WebView.CoreWebView2.ExecuteScriptAsync(
                            $"window.__onNativeAudioStarted && window.__onNativeAudioStarted('{wire}', {attemptId});"
                        );
                    });
                }
            );
        }
        else if (action == "stop")
        {
            _audioCapturer.Stop();
        }
        else if (action == "openScreenPermission")
        {
            NativeAudioCapturer.OpenAudioPrivacySettings();
        }
    }

    private void OnNavigationStarting(object? sender, CoreWebView2NavigationStartingEventArgs e)
    {
        if (Uri.TryCreate(e.Uri, UriKind.Absolute, out var uri) && uri.Scheme.StartsWith("http", StringComparison.OrdinalIgnoreCase))
        {
            if (!IsAllowedBridgeOrigin(e.Uri))
            {
                e.Cancel = true;
                try { Process.Start(new ProcessStartInfo(e.Uri) { UseShellExecute = true }); } catch { }
                return;
            }
            if (!uri.AbsolutePath.StartsWith("/live", StringComparison.OrdinalIgnoreCase))
            {
                _audioCapturer.Stop();
            }
        }
    }

    private void OnNavigationCompleted(object? sender, CoreWebView2NavigationCompletedEventArgs e)
    {
        if (!e.IsSuccess && e.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled)
        {
            ShowDisconnectedPlaceholder();
            return;
        }
        SyncWindowStateToWeb();
    }

    private void OnNewWindowRequested(object? sender, CoreWebView2NewWindowRequestedEventArgs e)
    {
        if (!IsAllowedBridgeOrigin(e.Uri))
        {
            e.Handled = true;
            try { Process.Start(new ProcessStartInfo(e.Uri) { UseShellExecute = true }); } catch { }
        }
    }

    private void OnPermissionRequested(object? sender, CoreWebView2PermissionRequestedEventArgs e)
    {
        if (IsAllowedBridgeOrigin(e.Uri)
            && e.PermissionKind is CoreWebView2PermissionKind.Microphone or CoreWebView2PermissionKind.ClipboardRead)
        {
            e.State = CoreWebView2PermissionState.Allow;
        }
    }

    private void OnWindowSizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (WindowState == WindowState.Maximized)
        {
            RootBorder.BorderThickness = new Thickness(0);
            return;
        }
        RootBorder.BorderThickness = new Thickness(1);
        var inferred = ActualWidth <= 520 ? MainWindowMode.Companion : MainWindowMode.Full;
        if (inferred != _layoutMode)
        {
            _layoutMode = inferred;
            SyncWindowStateToWeb();
        }
    }

    private void OnWindowClosing(object? sender, CancelEventArgs e)
    {
        _audioCapturer.Stop();
        if (!_isClosingForQuit)
        {
            e.Cancel = true;
            Hide();
        }
    }
}
