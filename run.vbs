Option Explicit

' VscodeCodebuddyMonitor launcher: starts agent_monitor.py with pythonw, no console window.
' If startup fails, writes logs\launcher.log and shows a message box.

Dim fso, sh, base, pyw, py, scriptPath, rc

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

base = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = base & "\.venv\Scripts\pythonw.exe"
py = base & "\.venv\Scripts\python.exe"
scriptPath = base & "\agent_monitor.py"

If Not fso.FileExists(pyw) Then
  Fail "pythonw.exe not found: " & pyw & vbCrLf & vbCrLf & _
       "Recreate the venv:" & vbCrLf & _
       "  uv venv .venv --python 3.12" & vbCrLf & _
       "  uv pip install --python .venv\Scripts\python.exe uiautomation comtypes"
End If

If Not fso.FileExists(scriptPath) Then
  Fail "agent_monitor.py not found in: " & base
End If

sh.CurrentDirectory = base
rc = sh.Run("""" & py & """ -c ""import uiautomation, comtypes""", 0, True)
If rc <> 0 Then
  Fail "Dependency import failed (exit code " & rc & ")." & vbCrLf & vbCrLf & _
       "See details with:" & vbCrLf & _
       "  """ & py & """ -c ""import uiautomation, comtypes"""
End If

rc = sh.Run("""" & pyw & """ """ & scriptPath & """", 0, False)
If rc <> 0 Then
  Fail "Failed to start pythonw (exit code " & rc & ")."
End If

Sub Fail(msg)
  Dim f
  On Error Resume Next
  If Not fso.FolderExists(base & "\logs") Then fso.CreateFolder base & "\logs"
  Set f = fso.OpenTextFile(base & "\logs\launcher.log", 8, True)
  f.WriteLine Now & " [ERROR] " & Replace(msg, vbCrLf, " | ")
  f.Close
  MsgBox msg, 16, "VscodeCodebuddyMonitor startup failed"
  WScript.Quit 1
End Sub
