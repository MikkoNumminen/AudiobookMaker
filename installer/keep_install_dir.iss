// keep_install_dir.iss — included from the [Code] section of setup.iss, and
// from installer/tests/keep_install_dir_test.iss, which compiles this exact
// file into a throwaway installer to exercise it.
//
// Why: the auto-updater in 3.24.0 and older wrote the install folder into its
// relaunch .bat as UTF-8, and cmd.exe decoded it in the OEM codepage. So an
// update of an app under "E:\Äänikirjat\AudiobookMaker" ran this installer
// with /DIR="E:\├ä├ñnikirjat\AudiobookMaker", and the app moved into that new
// folder. Those old versions keep doing it on their way to a fixed one: the
// .bat is written by the version being replaced, and only this installer is
// new code. So it recognises the garbled /DIR and installs into the folder
// the app was really in.
//
// Two checks, both only for a silent install (the updater's /VERYSILENT):
//
// 1. The first fix. A /DIR counts as a garbled copy of the previous install
//    folder when that folder does not exist and it has the shape the
//    garbling leaves: the same number of path parts, every ASCII part
//    identical, and each part that held non-ASCII letters longer but with
//    the same ASCII letters in the same order.
//
// 2. A machine that was already caught. After one bad update the garbled
//    folder exists, holds the newer app, and is the folder Inno has on
//    record, so check 1 never fires. The person keeps starting the stale
//    copy in the real folder, which updates into the garbled one again on
//    every launch. So the /DIR is also read back exactly: turned into the
//    OEM-codepage bytes cmd.exe decoded it from, and those bytes decoded as
//    UTF-8. When that gives a different folder that holds the app, and
//    garbling that folder again gives back the /DIR, the update goes to the
//    real folder. The garbled twin then loses its program files (never the
//    user's audiobooks or caches) so nothing can start the stale copy again.
//
// Anything else is a real choice and is left alone.

#ifndef AppExeName
  #define AppExeName "AudiobookMaker.exe"
#endif

const
  KeepDirCpOem = 1;          // CP_OEMCP: what cmd.exe decodes a .bat with
  KeepDirCpUtf8 = 65001;     // CP_UTF8: what the old updater wrote
  KeepDirStrictUtf8 = 8;     // MB_ERR_INVALID_CHARS

var
  KeepDirTarget: String;     // where the install really goes when rerouted
  KeepDirTwin: String;       // garbled copy to retire, '' for none
  KeepDirReroute: Boolean;

function KeepDirWideToBytes(CodePage: Cardinal; Flags: Cardinal;
  Wide: String; WideLen: Integer; Bytes: AnsiString; BytesLen: Integer;
  DefaultChar: Integer; UsedDefaultChar: Integer): Integer;
  external 'WideCharToMultiByte@kernel32.dll stdcall';

function KeepDirBytesToWide(CodePage: Cardinal; Flags: Cardinal;
  Bytes: AnsiString; BytesLen: Integer; Wide: String;
  WideLen: Integer): Integer;
  external 'MultiByteToWideChar@kernel32.dll stdcall';

// Folder of the installed version, as Inno recorded it.
function KeepDirReadPrevious(): String;
var
  SubKey: String;
begin
  // AppId is written "{{GUID}" in [Setup]: the doubled brace is an escape
  // that the other sections resolve but a Pascal string literal does not,
  // so it is collapsed here, at compile time. The key is "{GUID}_is1".
  SubKey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' +
            '{#StringChange(SetupSetting("AppId"), "{{", "{")}_is1';
  if not RegQueryStringValue(HKCU, SubKey, 'Inno Setup: App Path', Result) then
    if not RegQueryStringValue(HKLM, SubKey, 'Inno Setup: App Path', Result) then
      Result := '';
end;

function KeepDirIsAscii(const S: String): Boolean;
var
  I: Integer;
begin
  Result := True;
  for I := 1 to Length(S) do
    if Ord(S[I]) > 127 then
    begin
      Result := False;
      exit;
    end;
end;

// S with every non-ASCII character removed.
function KeepDirAsciiOnly(const S: String): String;
var
  I: Integer;
begin
  Result := '';
  for I := 1 to Length(S) do
    if Ord(S[I]) <= 127 then
      Result := Result + S[I];
end;

// Cuts the first path part off Path and returns it. Path keeps the rest.
function KeepDirNextPart(var Path: String): String;
var
  P: Integer;
begin
  P := Pos('\', Path);
  if P = 0 then
  begin
    Result := Path;
    Path := '';
  end
  else
  begin
    Result := Copy(Path, 1, P - 1);
    Path := Copy(Path, P + 1, Length(Path));
  end;
end;

function KeepDirLooksGarbled(Previous, Requested: String): Boolean;
var
  PrevPart, ReqPart: String;
  ChangedNonAscii: Boolean;
begin
  Result := False;
  ChangedNonAscii := False;
  while (Previous <> '') or (Requested <> '') do
  begin
    if (Previous = '') or (Requested = '') then
      exit; // different number of parts
    PrevPart := KeepDirNextPart(Previous);
    ReqPart := KeepDirNextPart(Requested);
    if KeepDirIsAscii(PrevPart) then
    begin
      if CompareText(PrevPart, ReqPart) <> 0 then
        exit; // garbling never touches an ASCII part
    end
    else if PrevPart <> ReqPart then
    begin
      // Garbling turns each non-ASCII letter into two or more characters
      // and leaves the ASCII ones where they were: "Äänikirjat" becomes
      // "├ä├ñnikirjat", longer, with the same "nikirjat". A part that fails
      // either test was renamed by a person.
      if (Length(ReqPart) <= Length(PrevPart)) or
         (KeepDirAsciiOnly(ReqPart) <> KeepDirAsciiOnly(PrevPart)) then
        exit;
      ChangedNonAscii := True;
    end;
  end;
  Result := ChangedNonAscii;
end;

// S encoded in FromCp and decoded again in ToCp. '' when either step fails;
// RejectInvalid makes invalid bytes a failure instead of a replacement character.
function KeepDirRecode(const S: String; FromCp, ToCp: Cardinal;
  RejectInvalid: Boolean): String;
var
  Bytes: AnsiString;
  ByteCount, WideCount: Integer;
  Flags: Cardinal;
begin
  Result := '';
  if S = '' then
    exit;
  ByteCount := KeepDirWideToBytes(FromCp, 0, S, Length(S), Bytes, 0, 0, 0);
  if ByteCount <= 0 then
    exit;
  SetLength(Bytes, ByteCount);
  if KeepDirWideToBytes(FromCp, 0, S, Length(S), Bytes, ByteCount, 0, 0)
     <> ByteCount then
    exit;
  Flags := 0;
  if RejectInvalid then
    Flags := KeepDirStrictUtf8;
  WideCount := KeepDirBytesToWide(ToCp, Flags, Bytes, ByteCount, Result, 0);
  if WideCount <= 0 then
    exit;
  SetLength(Result, WideCount);
  if KeepDirBytesToWide(ToCp, Flags, Bytes, ByteCount, Result, WideCount)
     <> WideCount then
    Result := '';
end;

// The folder the old updater meant when it passed Requested, or '' when
// Requested is not a garbled path. Exact: garbling the answer again must
// give back Requested, character for character.
function KeepDirUngarble(const Requested: String): String;
begin
  Result := '';
  if KeepDirIsAscii(Requested) then
    exit; // garbling only ever adds non-ASCII characters
  Result := KeepDirRecode(Requested, KeepDirCpOem, KeepDirCpUtf8, True);
  if (Result = '') or (Result = Requested) or
     (KeepDirRecode(Result, KeepDirCpUtf8, KeepDirCpOem, False) <> Requested) then
    Result := '';
end;

function KeepDirHoldsApp(const Dir: String): Boolean;
begin
  Result := (Dir <> '') and FileExists(AddBackslash(Dir) + '{#AppExeName}');
end;

// Call from InitializeSetup.
procedure KeepDirDecide();
var
  Previous, Requested, Meant: String;
begin
  KeepDirReroute := False;
  KeepDirTarget := '';
  KeepDirTwin := '';
  Requested := RemoveBackslashUnlessRoot(ExpandConstant('{param:DIR|}'));
  if not WizardSilent() or (Requested = '') then
    exit;

  // Check 1: the garbled folder does not exist yet.
  Previous := RemoveBackslashUnlessRoot(KeepDirReadPrevious());
  if (Previous <> '') and DirExists(Previous) and not DirExists(Requested)
     and KeepDirLooksGarbled(Previous, Requested) then
  begin
    KeepDirReroute := True;
    KeepDirTarget := Previous;
    Log('Garbled /DIR from an older updater: ' + Requested +
        '; installing into the previous folder instead: ' + Previous);
    exit;
  end;

  // Check 2: read the garbled /DIR back to the folder it was made from.
  Meant := RemoveBackslashUnlessRoot(KeepDirUngarble(Requested));
  if KeepDirHoldsApp(Meant) then
  begin
    KeepDirReroute := True;
    KeepDirTarget := Meant;
    if KeepDirHoldsApp(Requested) then
      KeepDirTwin := Requested;
    Log('Garbled /DIR from an older updater: ' + Requested +
        '; installing into the folder it was made from: ' + Meant);
  end;
end;

// Call from InitializeWizard, where the directory /DIR set can be replaced.
procedure KeepDirApply();
begin
  if KeepDirReroute then
    WizardForm.DirEdit.Text := KeepDirTarget;
end;

// Call from CurStepChanged(ssPostInstall), before KeepDirStartApp. Takes the
// program files out of the garbled twin, so the stale app there can no longer
// be started (by the old .bat, a pinned shortcut, or by hand) and update into
// the wrong folder again. Only files this installer puts in {app}; the
// person's audiobooks and conversion caches in that folder stay.
procedure KeepDirRetireTwin();
var
  Twin, Probe: String;
  SameFolder: Boolean;
begin
  if KeepDirTwin = '' then
    exit;
  Twin := AddBackslash(KeepDirTwin);
  // The twin's name differs from {app}, but it could still be the same
  // folder (a junction or link someone made to get out of the loop). Then
  // deleting "its" program files would delete the ones just installed. A
  // file written in {app} that shows up in the twin settles it. Its name is
  // new each time, and an existing file is never written over.
  Probe := 'keep_install_dir_' +
           GetDateTimeString('yyyymmddhhnnss', #0, #0) + '.probe';
  // Two steps on purpose: whether Pascal Script short-circuits "or" is not
  // something to bet a user's file on.
  if FileExists(ExpandConstant('{app}\') + Probe) then
  begin
    Log('A file named like the folder probe exists; leaving the garbled copy alone');
    exit;
  end;
  if not SaveStringToFile(ExpandConstant('{app}\') + Probe, 'probe', False) then
  begin
    Log('Could not write the folder probe; leaving the garbled copy alone');
    exit;
  end;
  SameFolder := FileExists(Twin + Probe);
  DeleteFile(ExpandConstant('{app}\') + Probe);
  if SameFolder then
  begin
    Log('The garbled folder is the install folder itself; leaving it alone');
    exit;
  end;
  if not DeleteFile(Twin + '{#AppExeName}') then
    Log('Could not delete the garbled copy''s app: ' + Twin + '{#AppExeName}');
  DelTree(Twin + '_internal', True, True, True);
  DeleteFile(Twin + 'unins000.exe');
  DeleteFile(Twin + 'unins000.dat');
  Log('Retired the program files of the garbled copy in ' + KeepDirTwin +
      '; other files there were left alone');
end;

// Call from CurStepChanged(ssPostInstall). The old .bat relaunches the app
// from the garbled path, where no app is left, so start it from where it
// really is. That relaunch is not silent: cmd's START falls back to the shell
// for a missing file, and the shell shows a one-time "Windows cannot find"
// box. Leaving the stale app there instead would be worse: it would start
// next to this one (the single-instance check asks the person whether to open
// a second window) and keep the loop alive. See docs/FINDINGS.md F-016.
procedure KeepDirStartApp();
var
  ResultCode: Integer;
begin
  if KeepDirReroute then
    Exec(ExpandConstant('{app}\{#AppExeName}'), '--installed', ExpandConstant('{app}'),
         SW_SHOWNORMAL, ewNoWait, ResultCode);
end;
