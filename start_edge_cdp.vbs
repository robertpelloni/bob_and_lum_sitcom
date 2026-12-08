' One-click Edge CDP recovery (see start_edge_cdp.ps1 for the root cause).
Set WshShell = CreateObject("WScript.Shell")
WshShell.Run "powershell.exe -ExecutionPolicy Bypass -File ""C:\Users\hyper\workspace\bob_and_lum_sitcom\start_edge_cdp.ps1""", 1, False
