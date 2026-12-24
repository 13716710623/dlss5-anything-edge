# Keeps the DLSS Anything master-switch window (a normal Edge popup window)
# visible above Edge and other windows while it exists. The window itself is
# created and closed by the Edge extension; this helper never creates it.
# Runs hidden from HKCU\...\Run.

Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class DshDlssSwitchTopmost {
  [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
  public static extern IntPtr FindWindow(string className, string windowTitle);
  [DllImport("user32.dll")]
  public static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll")]
  public static extern bool IsIconic(IntPtr hWnd);
  [DllImport("user32.dll")]
  public static extern bool ShowWindow(IntPtr hWnd, int cmd);
  [DllImport("user32.dll")]
  public static extern int GetWindowLong(IntPtr hWnd, int index);
  [DllImport("user32.dll")]
  public static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);

  public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
  public const uint SWP_NOSIZE = 0x0001;
  public const uint SWP_NOACTIVATE = 0x0010;
  public const uint SWP_SHOWWINDOW = 0x0040;
  public const int GWL_EXSTYLE = -20;

  public static void KeepVisible(IntPtr hWnd, int x, int y, bool move) {
    if (IsIconic(hWnd)) ShowWindow(hWnd, 9);        // SW_RESTORE
    if (!IsWindowVisible(hWnd)) ShowWindow(hWnd, 4); // SW_SHOWNOACTIVATE
    uint flags = SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW;
    if (!move) flags |= 0x0002;                     // SWP_NOMOVE
    SetWindowPos(hWnd, HWND_TOPMOST, x, y, 0, 0, flags);
  }
}
"@

$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\DshDlssSwitchTopmost', [ref]$createdNew)
if (-not $createdNew) { exit 0 }

$title = 'DLSS 5 ' + [char]0x603B + [char]0x5F00 + [char]0x5173
$last = [IntPtr]::Zero

while ($true) {
  try {
    $h = [DshDlssSwitchTopmost]::FindWindow('Chrome_WidgetWin_1', $title)
    if ($h -ne [IntPtr]::Zero) {
      if ($h -ne $last) {
        [DshDlssSwitchTopmost]::KeepVisible($h, 100, 100, $true)
        $last = $h
      } else {
        $ex = [DshDlssSwitchTopmost]::GetWindowLong($h, [DshDlssSwitchTopmost]::GWL_EXSTYLE)
        if (-not [DshDlssSwitchTopmost]::IsWindowVisible($h) -or (($ex -band 0x8) -eq 0)) {
          [DshDlssSwitchTopmost]::KeepVisible($h, 0, 0, $false)
        }
      }
    } else {
      $last = [IntPtr]::Zero
    }
  } catch {
  }
  Start-Sleep -Milliseconds 400
}
