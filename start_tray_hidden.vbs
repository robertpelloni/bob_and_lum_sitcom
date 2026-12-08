' Console-independent tray launcher. Double-click to run the Bob & Lum tray
' without a console window: closing a terminal can never kill the tray again.
Set WshShell = CreateObject("WScript.Shell")
WshShell.Run "powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden -File ""C:\Users\hyper\workspace\bob_and_lum_sitcom\start_tray_hidden.ps1""", 0, False
