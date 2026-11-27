; Custom NSIS hooks for the IRIS installer (included by electron-builder).

!macro customUnInstall
  ; Stop the hub we started (best effort; only the pid IRIS recorded itself) and remove the
  ; logon task IRIS registered. Failures are ignored: these may simply not exist.
  IfFileExists "$LOCALAPPDATA\IRIS\runtime\venv\Scripts\python.exe" 0 +2
    nsExec::Exec '"$LOCALAPPDATA\IRIS\runtime\venv\Scripts\python.exe" "$INSTDIR\resources\hub-bundle\packaging\hubctl.py" stop'
  IfFileExists "$LOCALAPPDATA\IRIS\runtime\python\python.exe" 0 +2
    nsExec::Exec '"$LOCALAPPDATA\IRIS\runtime\python\python.exe" "$INSTDIR\resources\hub-bundle\packaging\hubctl.py" stop'
  nsExec::Exec 'schtasks /Delete /TN "IRIS Hub" /F'

  ; User data (conversation memory, hub token, models config, backups, runtime) is KEPT unless
  ; the user explicitly says otherwise. Silent uninstalls always keep it.
  ; Automation hook (scripts/installer_smoke.ps1): an empty marker file in the install dir makes
  ; even a silent uninstall delete the data. Nothing else creates it. No command-line parsing so
  ; this does not depend on which NSIS helper macros electron-builder happens to include.
  IfFileExists "$INSTDIR\.delete-iris-data" delete_data
  IfSilent keep_data
  MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Also delete your IRIS data (memory database, hub token, backups, settings)?$\r$\n$\r$\nChoose No to keep it for a future reinstall." IDNO keep_data
  delete_data:
    RMDir /r "$LOCALAPPDATA\IRIS"
    RMDir /r "$APPDATA\IRIS"
  keep_data:
!macroend
