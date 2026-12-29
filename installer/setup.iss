; =============================================================================
; AudiobookMaker - Inno Setup 6 Installer Script
; =============================================================================
;
; Build requirements:
;   - Inno Setup 6.x  (https://jrsoftware.org/isinfo.php)
;   - The application must be built first so that dist\AudiobookMaker\ exists
;     relative to the root of the repository (one level above this file).
;
; To compile:
;   Open this file in the Inno Setup Compiler (ISCC) or run:
;     ISCC.exe installer\setup.iss
;   from the repository root, or adjust SourceDir below accordingly.
;
; Output:
;   installer\Output\AudiobookMaker-Setup-{#MyAppVersion}.exe
; =============================================================================


; -----------------------------------------------------------------------------
; Version definition — MUST stay in sync with src/auto_updater.py APP_VERSION.
; CI enforces this via a guard step in .github/workflows/build-release.yml
; (see the "Verify Inno Setup version matches APP_VERSION" step) and then
; rewrites this line at release time from the git tag. Any local / off-CI
; build picks up the value baked in here, so do not let it drift.
; -----------------------------------------------------------------------------
#define MyAppVersion "3.24.4"


; -----------------------------------------------------------------------------
; [Setup] — Global installer metadata and behaviour
; -----------------------------------------------------------------------------
[Setup]

; Unique application identifier. Changing this GUID causes Windows to treat
; the new installer as a completely different application. Keep it stable
; across version updates so that upgrades work correctly.
AppId={{A3F2C1D4-8B7E-4F6A-9C2D-1E5B3A7F0D8C}

; Human-readable application name shown throughout the installer UI and in
; "Add or Remove Programs".
AppName=AudiobookMaker

; Version string shown in "Add or Remove Programs" and the title bar.
AppVersion={#MyAppVersion}

; Publisher name shown in "Add or Remove Programs".
AppPublisher=AudiobookMaker

; Publisher URL shown in "Add or Remove Programs". Leave blank if not set.
AppPublisherURL=

; Support URL shown in "Add or Remove Programs". Leave blank if not set.
AppSupportURL=

; Updates URL shown in "Add or Remove Programs". Leave blank if not set.
AppUpdatesURL=

; Copyright string embedded in the uninstaller executable.
AppCopyright=Copyright (C) 2026 AudiobookMaker Contributors

; Per-user install — no admin/UAC prompt needed. This is critical for the
; auto-updater which runs the installer silently without elevation.
DefaultDirName={localappdata}\Programs\AudiobookMaker

; Name of the Start Menu folder created for the app shortcuts.
DefaultGroupName=AudiobookMaker

; Allow the user to choose a different Start Menu folder name.
AllowNoIcons=yes

; Path to the MIT license file shown on the License page.
; The path is relative to the location of this .iss file.
LicenseFile=..\LICENSE.txt

; Directory where the compiled installer executable is placed.
OutputDir=Output

; Final installer filename (without the .exe extension).
OutputBaseFilename=AudiobookMaker-Setup-{#MyAppVersion}

; Installer icon — shown in the Windows taskbar and on the installer window.
; Path is relative to this .iss file.
SetupIconFile=..\assets\icon.ico

; Compression algorithm and level used when packing application files.
; lzma2/ultra64 gives the best compression ratio for large bundles.
Compression=lzma2/ultra64
SolidCompression=yes

; Require Windows 10 (build 10.0) or later. The installer will refuse to run
; on older Windows versions.
MinVersion=10.0

; Restrict installation to 64-bit compatible systems only.
ArchitecturesAllowed=x64compatible

; Install into the native 64-bit directories (i.e. avoid WOW64 redirection).
ArchitecturesInstallIn64BitMode=x64compatible

; Display a "Welcome" wizard page before any other pages.
DisableWelcomePage=no

; Show a "Ready to Install" summary page before copying files.
DisableReadyPage=no

; Show an "Installation finished" page at the end.
DisableFinishedPage=no

; End the programs that keep our files open, also without their consent. An
; engine left behind by an app that was closed during a conversion does not
; answer a polite request, and the silent install stopped halfway.
CloseApplications=force

; The person may have moved the app folder and left a junction in its place.
; Inno Setup 6.7 refuses to pass through one. This installer runs with the
; person's own rights, so the guard protects nothing here.
#if Ver >= 0x06070000
RedirectionGuard=no
#endif

; Named mutex used by the app's single-instance guard (src/single_instance.py).
; When running with /VERYSILENT, Inno Setup uses this to wait for the app
; to exit before overwriting files — prevents "file in use" failures.
AppMutex=AudiobookMaker_SingleInstance

; Held by this installer while it runs. An app opened by hand during an update
; sees it and closes again, instead of locking the files being replaced
; (src/process_lock.py, src/main.py).
SetupMutex=AudiobookMaker_Setup

; Restart the application after installation if it was running beforehand
; and had to be closed.
RestartApplications=yes

; Per-user install — no admin privileges needed. Required for the
; auto-updater to work without UAC prompts.
PrivilegesRequired=lowest

; Show the "Run AudiobookMaker after setup finishes" checkbox on the last page.
; The checkbox is checked by default.
UninstallDisplayIcon={app}\AudiobookMaker.exe

; Wizard style — "modern" gives the clean two-panel layout introduced in
; Inno Setup 6. Use "classic" for the older single-panel look.
WizardStyle=modern


; -----------------------------------------------------------------------------
; [Languages] — Localisation
; -----------------------------------------------------------------------------
[Languages]

; Include the built-in English translation that ships with Inno Setup.
Name: "english"; MessagesFile: "compiler:Default.isl"


; -----------------------------------------------------------------------------
; [Tasks] — Optional installation tasks shown as checkboxes in the wizard
; -----------------------------------------------------------------------------
[Tasks]

; Desktop shortcut — shown as a checkbox on the "Select Additional Tasks" page.
; Checked by default (Flags: checkedonce means it defaults to checked only on
; the first install; on upgrades the previous user choice is remembered).
Name: "desktopicon";       \
  Description: "{cm:CreateDesktopIcon}"; \
  GroupDescription: "{cm:AdditionalIcons}"; \
  Flags: checkedonce



; -----------------------------------------------------------------------------
; [Files] — Files to copy to the installation directory
; -----------------------------------------------------------------------------
[InstallDelete]
; Up to 3.24.x the OCR programs were in _internal itself. They are in
; _internal\ocr now; the old copies are about 80 MB that nothing uses.
Type: files; Name: "{app}\_internal\tesseract.exe"
Type: files; Name: "{app}\_internal\gswin64c.exe"
Type: files; Name: "{app}\_internal\gsdll64.dll"
Type: filesandordirs; Name: "{app}\_internal\tessdata"

[Files]

; Copy the entire PyInstaller output folder (dist\AudiobookMaker\) into the
; installation directory. The {app} constant resolves to the directory the
; user chose on the "Select Destination Location" wizard page.
;
; Flags:
;   ignoreversion     — always overwrite regardless of version information
;                       (useful for Python bundles that embed no version data)
;   recursesubdirs    — copy all sub-folders recursively
;   createallsubdirs  — recreate the original sub-folder structure
Source: "..\dist\AudiobookMaker\*"; \
  DestDir: "{app}"; \
  Excludes: "\_internal\assets\icon.png,\_internal\build_stamp.txt"; \
  Flags: ignoreversion recursesubdirs createallsubdirs

; The update splash of every version up to 3.24.4 keeps this picture open while
; the silent install runs. Replacing it fails there, and Setup then aborts
; halfway (exit code 5), so an update must never write over it. A changed
; picture needs a new file name.
Source: "..\dist\AudiobookMaker\_internal\assets\icon.png"; \
  DestDir: "{app}\_internal\assets"; \
  Flags: onlyifdoesntexist

; Keep this entry last. The app compares the stamp with its own version to
; notice a half-finished update (detect_inconsistent_install), so the new stamp
; may only arrive after every other file.
Source: "..\dist\AudiobookMaker\_internal\build_stamp.txt"; \
  DestDir: "{app}\_internal"; \
  Flags: ignoreversion


; -----------------------------------------------------------------------------
; [Icons] — Shortcuts created by the installer
; -----------------------------------------------------------------------------
[Icons]

; Start Menu shortcut inside the folder named by DefaultGroupName.
Name: "{group}\AudiobookMaker"; \
  Filename: "{app}\AudiobookMaker.exe"; \
  IconFilename: "{app}\AudiobookMaker.exe"; \
  Comment: "Launch AudiobookMaker"

; Start Menu shortcut to the uninstaller so users can remove the app from
; the Start Menu without opening "Add or Remove Programs".
Name: "{group}\Uninstall AudiobookMaker"; \
  Filename: "{uninstallexe}"; \
  Comment: "Uninstall AudiobookMaker"

; Desktop shortcut — only created when the "desktopicon" task is selected.
Name: "{autodesktop}\AudiobookMaker"; \
  Filename: "{app}\AudiobookMaker.exe"; \
  IconFilename: "{app}\AudiobookMaker.exe"; \
  Comment: "Launch AudiobookMaker"; \
  Tasks: desktopicon


; -----------------------------------------------------------------------------
; [Run] — Commands executed after files have been copied
; -----------------------------------------------------------------------------
[Run]

; Offer to launch AudiobookMaker immediately after installation completes.
; The "postinstall" flag adds a checkbox on the final wizard page.
; "skipifsilent" skips this step during silent (/SILENT or /VERYSILENT) installs.
; --installed: open although this installer is still running.
Filename: "{app}\AudiobookMaker.exe"; \
  Parameters: "--installed"; \
  Description: "{cm:LaunchProgram,AudiobookMaker}"; \
  Flags: nowait postinstall skipifsilent


; -----------------------------------------------------------------------------
; [Registry] — Registry entries written by the installer
; -----------------------------------------------------------------------------
[Registry]

; --- "Add or Remove Programs" / "Programs and Features" registration ---
; These keys cause Windows to display AudiobookMaker in the installed-programs
; list with publisher, version, and uninstall information.

Root: HKCU; \
  Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\{#SetupSetting("AppId")}_is1"; \
  ValueType: string; ValueName: "DisplayName"; \
  ValueData: "AudiobookMaker"; \
  Flags: uninsdeletekey

Root: HKCU; \
  Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\{#SetupSetting("AppId")}_is1"; \
  ValueType: string; ValueName: "DisplayVersion"; \
  ValueData: "{#MyAppVersion}"

Root: HKCU; \
  Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\{#SetupSetting("AppId")}_is1"; \
  ValueType: string; ValueName: "Publisher"; \
  ValueData: "AudiobookMaker"



; -----------------------------------------------------------------------------
; [UninstallDelete] — Extra items removed during uninstallation
; -----------------------------------------------------------------------------
[UninstallDelete]

; Clean up app-owned runtime artefacts in the install dir.
; NOTE: *.mp3 files are the user's generated audiobooks — they live in
; {app} directly and MUST survive uninstall / reinstall.
Type: files; Name: "{app}\*.log"
Type: files; Name: "{app}\*.tmp"
; Written by the engine's Python when it uses the app's modules.
Type: filesandordirs; Name: "{app}\_internal\src\__pycache__"
Type: filesandordirs; Name: "{app}\_internal\scripts\__pycache__"


; -----------------------------------------------------------------------------
; [Code] — Pascal script for custom installer logic
; -----------------------------------------------------------------------------
[Code]

// ---------------------------------------------------------------------------
// SHChangeNotify — Win32 API call used to refresh the Windows shell after
// file-association registry keys have been written.
// ---------------------------------------------------------------------------
// Inno Setup's Pascal Script does not support the `Pointer` type in external
// function declarations, so we declare the two pointer parameters as
// Cardinal (the native pointer width on 32-bit; Inno Setup installers are
// 32-bit) and always pass 0 (= NULL) from the call site.
procedure SHChangeNotify(wEventId: Integer; uFlags: Cardinal;
  dwItem1: Cardinal; dwItem2: Cardinal);
  external 'SHChangeNotify@shell32.dll stdcall';

const
  // Shell change-notification constants used to signal that file-type
  // associations have been updated.
  SHCNE_ASSOCCHANGED = $08000000;
  SHCNF_IDLIST       = $0000;

// Undo the garbled /DIR that the updater in 3.24.0 and older passes for a
// non-ASCII install folder. See the file for the full story.
#include "keep_install_dir.iss"

// ---------------------------------------------------------------------------
// CurStepChanged — Called by Inno Setup at each major step transition.
// We use the ssPostInstall step to notify the shell of association changes
// after all registry keys have been written.
// ---------------------------------------------------------------------------
procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    KeepDirRetireTwin();
    KeepDirStartApp();

    // Only refresh associations if the user opted in to the pdfassoc task.
    if WizardIsTaskSelected('pdfassoc') then
    begin
      // Tell the shell that file associations have changed. This causes
      // Explorer to refresh icons and default-program information.
      SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, 0, 0);
    end;
  end;
end;

// ---------------------------------------------------------------------------
// No "uninstall the previous version first" step, on purpose.
//
// There used to be one (UninstallPreviousVersion). It built the uninstall
// key from the raw AppId setting, which keeps the [Setup] brace escape and
// reads "{{GUID}_is1", so it never found the real "{GUID}_is1" key and never
// ran (in HKCU, HKLM or HKLM32). It was deleted rather than fixed, because
// a working version breaks the common case: Inno's uninstaller finishes from
// a copy of itself in %TEMP%, so ewWaitUntilTerminated returns early, and its
// last act deletes the unins000.exe the new install has just written. Tested
// with a throwaway installer: every second in-place update left the app with
// no uninstaller. In-place updates need no uninstall step anyway, since Inno
// overwrites the files. The one case it was meant for, the app changing
// folders, is what keep_install_dir.iss now prevents for the updater.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// InitializeSetup — Called before the installer wizard is shown.
// Enforces Windows 10+ and decides the install folder (keep_install_dir.iss).
// ---------------------------------------------------------------------------
function InitializeSetup(): Boolean;
var
  Version: TWindowsVersion;
begin
  GetWindowsVersionEx(Version);

  // Windows 10 has MajorVersion = 10. Reject anything older.
  if Version.Major < 10 then
  begin
    MsgBox(
      'AudiobookMaker requires Windows 10 or later.' + #13#10 +
      'Your operating system is not supported.' + #13#10#13#10 +
      'Please upgrade to Windows 10 or later and run this installer again.',
      mbCriticalError,
      MB_OK
    );
    Result := False;
    exit;
  end;

  KeepDirDecide();

  Result := True;
end;

// ---------------------------------------------------------------------------
// InitializeWizard — Called once the wizard exists, after /DIR has been
// applied. The only place the install folder can still be replaced.
// ---------------------------------------------------------------------------
procedure InitializeWizard();
begin
  KeepDirApply();
end;

// ---------------------------------------------------------------------------
// CurUninstallStepChanged — Called at each step of the uninstall process.
// We use usPostUninstall to refresh the shell after association keys have
// been removed so that .pdf icons revert to their previous state immediately.
// ---------------------------------------------------------------------------
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
  begin
    // Refresh the shell regardless of whether the pdfassoc task was active,
    // since the user might be uninstalling after a re-run that added it.
    SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, 0, 0);
  end;
end;
