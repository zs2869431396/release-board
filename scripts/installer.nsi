Unicode True
RequestExecutionLevel user
!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"

Name "Release Board"
OutFile "${SETUP}"
BrandingText "Release Board · 发布看板"
SetCompressor zlib
!define APPKEY "Software\Release-Board"
!define UNINSTALLKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Release-Board"
InstallDir "$LOCALAPPDATA\Release-Board"
InstallDirRegKey HKCU "${APPKEY}" "InstallDir"

!define MUI_ICON "${STAGE}\assets\app.ico"
!define MUI_UNICON "${STAGE}\assets\app.ico"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "欢迎安装 Release Board"
!define MUI_WELCOMEPAGE_TEXT "把需求、分支和发布记录放在一起。$\r$\n$\r$\n安装程序已包含 Python 运行环境，只为当前用户安装。$\r$\n$\r$\n升级会关闭本机看板服务，保留已有配置、项目记录和浏览器资料。"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$SYSDIR\wscript.exe"
!define MUI_FINISHPAGE_RUN_PARAMETERS "$\"$INSTDIR\launch.vbs$\""
!define MUI_FINISHPAGE_RUN_TEXT "立即打开 Release Board"
!insertmacro MUI_PAGE_FINISH

!define MUI_UNCONFIRMPAGE_TEXT_TOP "将移除 Release Board 程序和内置运行环境。配置、项目记录和浏览器资料会保留在安装目录中。"
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP|MB_OK "此安装包需要 64 位 Windows。" /SD IDOK
    Abort
  ${EndIf}
FunctionEnd

!macro StopReleaseBoard
  ${If} ${FileExists} "$INSTDIR\launch.vbs"
    InitPluginsDir
    SetOutPath "$PLUGINSDIR"
    File "stop_app.ps1"
    DetailPrint "正在关闭此目录中的 Release Board…"
    nsExec::ExecToStack /TIMEOUT=30000 '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "$PLUGINSDIR\stop_app.ps1" -InstallDir "$INSTDIR"'
    Pop $0
    Pop $1
    ${If} $0 != 0
      MessageBox MB_ICONSTOP|MB_OK "无法关闭看板服务，请关闭看板和相关 AI 客户端后重试。" /SD IDOK
      Abort
    ${EndIf}
  ${EndIf}
!macroend

Section "Release Board"
  SetShellVarContext current
  !insertmacro StopReleaseBoard
  SetOutPath "$INSTDIR"
  File /r "${STAGE}\*"
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  ${GetParameters} $0
  ClearErrors
  ${GetOptions} $0 "/NOSHORTCUT" $1
  ${If} ${Errors}
    CreateDirectory "$SMPROGRAMS\Release Board"
    CreateShortCut "$DESKTOP\Release Board.lnk" "$SYSDIR\wscript.exe" '"$INSTDIR\launch.vbs"' "$INSTDIR\assets\app.ico"
    CreateShortCut "$SMPROGRAMS\Release Board\Release Board.lnk" "$SYSDIR\wscript.exe" '"$INSTDIR\launch.vbs"' "$INSTDIR\assets\app.ico"
    CreateShortCut "$SMPROGRAMS\Release Board\卸载 Release Board.lnk" "$INSTDIR\Uninstall.exe"
    WriteRegDWORD HKCU "${APPKEY}" "Shortcuts" 1
  ${Else}
    ReadRegStr $0 HKCU "${APPKEY}" "InstallDir"
    ${If} $0 != ""
    ${AndIf} $0 != $INSTDIR
      ; An isolated /NOSHORTCUT test install must not replace another installation's registration.
      Goto done
    ${EndIf}
  ${EndIf}

  WriteRegStr HKCU "${APPKEY}" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALLKEY}" "DisplayName" "Release Board"
  WriteRegStr HKCU "${UNINSTALLKEY}" "DisplayIcon" "$INSTDIR\assets\app.ico"
  WriteRegStr HKCU "${UNINSTALLKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALLKEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALLKEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINSTALLKEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALLKEY}" "NoRepair" 1
  done:
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  !insertmacro StopReleaseBoard
  SetOutPath "$TEMP"
  ReadRegStr $0 HKCU "${APPKEY}" "InstallDir"
  ${If} $0 == $INSTDIR
    ReadRegDWORD $1 HKCU "${APPKEY}" "Shortcuts"
    ${If} $1 == 1
      Delete "$DESKTOP\Release Board.lnk"
      Delete "$SMPROGRAMS\Release Board\Release Board.lnk"
      Delete "$SMPROGRAMS\Release Board\卸载 Release Board.lnk"
      RMDir "$SMPROGRAMS\Release Board"
    ${EndIf}
    DeleteRegKey HKCU "${UNINSTALLKEY}"
    DeleteRegKey HKCU "${APPKEY}"
  ${EndIf}
  !include "${REMOVE_FILES}"
  RMDir "$INSTDIR\runtime\python"
  RMDir "$INSTDIR\runtime"
  RMDir "$INSTDIR\__pycache__"
  RMDir "$INSTDIR\assets"
  RMDir "$INSTDIR\static"
  RMDir "$INSTDIR\scripts"
  RMDir "$INSTDIR\deploy"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
