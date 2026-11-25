Option Explicit

' VscodeCodebuddyMonitor stopper: terminates the pythonw process whose PID is stored in
' logs\vscode-codebuddy-monitor.pid, after verifying that it is really agent_monitor.py.

Dim fso, base, pidFile, f, pidText, pid, wmi, procs, p, found

Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pidFile = base & "\logs\vscode-codebuddy-monitor.pid"

If Not fso.FileExists(pidFile) Then
  Notify "VscodeCodebuddyMonitor is not running." & vbCrLf & vbCrLf & _
         "PID file not found:" & vbCrLf & pidFile, 64
  WScript.Quit 0
End If

Set f = fso.OpenTextFile(pidFile, 1)
pidText = Trim(f.ReadAll)
f.Close

If pidText = "" Or Not IsNumeric(pidText) Then
  Notify "Invalid PID file:" & vbCrLf & pidFile & vbCrLf & vbCrLf & _
         "Content: " & pidText, 48
  WScript.Quit 1
End If

pid = CLng(pidText)
Set wmi = GetObject("winmgmts:\\.\root\cimv2")
Set procs = wmi.ExecQuery("SELECT ProcessId, CommandLine FROM Win32_Process WHERE ProcessId=" & pid)

found = False
For Each p In procs
  If InStr(LCase(p.CommandLine & ""), "agent_monitor.py") > 0 Then
    found = True
    p.Terminate()
  End If
Next

If found Then
  LogLine "Stopped agent_monitor.py (PID " & pid & ") via stop.vbs"
  fso.DeleteFile pidFile, True
  Notify "VscodeCodebuddyMonitor stopped (PID " & pid & ").", 64
Else
  fso.DeleteFile pidFile, True
  Notify "Process PID " & pid & " is not running or is not VscodeCodebuddyMonitor." & vbCrLf & _
         "Stale PID file removed; nothing was killed.", 48
End If

Sub Notify(msg, icon)
  If InStr(LCase(WScript.FullName), "cscript") > 0 Then
    WScript.Echo msg
  Else
    MsgBox msg, icon, "VscodeCodebuddyMonitor"
  End If
End Sub

Sub LogLine(s)
  Dim lf
  On Error Resume Next
  Set lf = fso.OpenTextFile(base & "\logs\launcher.log", 8, True)
  lf.WriteLine Now & " [INFO] " & s
  lf.Close
End Sub
