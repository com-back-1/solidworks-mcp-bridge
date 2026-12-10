' Launch the floating status monitor with no console window.
' Paths are resolved relative to this script, so the repo can live anywhere.
Option Explicit

Dim fso, sh, base, pyw, script
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

base   = fso.GetParentFolderName(WScript.ScriptFullName)
pyw    = base & "\.venv\Scripts\pythonw.exe"
script = base & "\monitor_ui.py"

If Not fso.FileExists(pyw) Then
    MsgBox "Python for the virtual environment was not found:" & vbCrLf & pyw & vbCrLf & vbCrLf & _
           "Create it first:" & vbCrLf & _
           "    python -m venv .venv" & vbCrLf & _
           "    .\.venv\Scripts\python.exe -m pip install -e .", _
           vbExclamation, "solidworks-mcp"
    WScript.Quit 1
End If

sh.CurrentDirectory = base
sh.Run """" & pyw & """ """ & script & """", 0, False
