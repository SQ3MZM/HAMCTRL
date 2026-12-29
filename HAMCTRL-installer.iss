; ============================================================================
;  HAMCTRL-installer.iss — instalator HAM RADIO CTRL (Inno Setup)
; ============================================================================
;  Buduje: HAMCTRL-Setup.exe
;
;  WYMAGA: Inno Setup 6+ (https://jrsoftware.org/isdl.php)
;
;  UZYCIE:
;    1. Zbuduj najpierw HAM-RADIO-CTRL.exe (py build_server.py)
;    2. Otworz ten plik w Inno Setup Compiler
;    3. Build -> Compile (albo F9)
;    4. Wynik: Output\HAMCTRL-Setup.exe
;
;  Instalator:
;    - instaluje HAM-RADIO-CTRL.exe do Program Files\HAM RADIO CTRL
;    - tworzy skroty (pulpit + menu Start)
;    - przy pierwszym uruchomieniu EXE otwiera przegladarke
;    - dane usera (config, users, .env) ida do %APPDATA%\HAMCTRL
;      (bo Program Files jest read-only - config.py to obsluguje)
;    - deinstalator w Panelu sterowania
; ============================================================================

#define AppName "HAM RADIO CTRL"
; Trzymaj zgodne z VERSION (root repo) i SERVER_VERSION w webapp.py -
; wszystkie trzy bumpowane razem tylko przy release, nie przy kazdym commicie
; (to inny numer niz znacznik [build] BUILD-YYYY-MM-DD-... w logu startowym,
; ktory zmienia sie prawie na kazdy commit i sluzy do potwierdzenia ze EXE
; spakowal najnowszy kod - nie do publicznego wersjonowania).
#define AppVersion "2.0.22"
#define AppPublisher "Franek (Claude.ai) & SQ3MZM Tom"
#define AppExeName "HAM-RADIO-CTRL.exe"
#define AppURL "https://github.com/SQ3MZM/HAMCTRL"

[Setup]
; AppId: unikalny identyfikator (nie zmieniaj miedzy wersjami tego samego produktu)
AppId={{A7F3C2E1-8B4D-4E6A-9C1F-HAMCTRL000001}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
DefaultDirName={autopf}\HAM RADIO CTRL
DefaultGroupName=HAM RADIO CTRL
; Pozwol userowi wybrac katalog
DisableProgramGroupPage=yes
; Instalacja do Program Files wymaga admina
PrivilegesRequired=admin
OutputBaseFilename=HAMCTRL-Setup
OutputDir=Output
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; Ikona instalatora (icon.ico obok skryptu budowania)
SetupIconFile=icon.ico
; Minimalne wersje Windows (Win10+)
MinVersion=10.0

[Languages]
Name: "polish"; MessagesFile: "compiler:Languages\Polish.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
; Auto-odnawianie certyfikatu Let's Encrypt (zalecane dla serwera
; dzialajacego 24/7 ze zdalnym dostepem). Domyslnie WLACZONE.
Name: "autocert"; Description: "Automatyczne odnawianie certyfikatu Let's Encrypt (sprawdzane codziennie, w tle)"; GroupDescription: "Zdalny dostep:"

[Files]
; Glowny EXE (spakowany serwer). Sciezka wzgledna - popraw jesli EXE gdzie indziej.
Source: "dist\{#AppExeName}"; DestDir: "{app}"; Flags: ignoreversion
; Opcjonalnie README/instrukcja dla klubu
; Source: "README-KLUB.txt"; DestDir: "{app}"; Flags: ignoreversion isreadme

[Icons]
; Menu Start
Name: "{group}\HAM RADIO CTRL"; Filename: "{app}\{#AppExeName}"
; Reset hasla admina (gdy klub zapomni) - uruchamia EXE z flaga
Name: "{group}\Reset hasla admina"; Filename: "{app}\{#AppExeName}"; Parameters: "--reset-admin"
; Generowanie certyfikatu Let's Encrypt - win-acme wymaga admina. EXE sam
; prosi o podniesienie uprawnien (UAC) przy --gen-cert, wiec wystarczy
; kliknac skrot i potwierdzic monit. Osobny skrot uruchamiany raz na ~90 dni.
; Serwer na co dzien dziala BEZ admina.
Name: "{group}\Wygeneruj certyfikat (jako admin)"; Filename: "{app}\{#AppExeName}"; Parameters: "--gen-cert"
Name: "{group}\Odinstaluj HAM RADIO CTRL"; Filename: "{uninstallexe}"
; Pulpit (opcjonalny - task desktopicon)
Name: "{autodesktop}\HAM RADIO CTRL"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
; Regula firewall (raz przy instalacji) - pozwala na nasluch portow serwera,
; zeby Defender nie pytal o dostep do sieci przy KAZDYM uruchomieniu.
; Obejmuje porty: 8000/8001 (HTTP/HTTPS), 9400-9444 (audio/FT8), 2238 (WSJT-X).
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""HAM RADIO CTRL"""; Flags: runhidden waituntilterminated
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""HAM RADIO CTRL"" dir=in action=allow program=""{app}\{#AppExeName}"" enable=yes profile=any"; Flags: runhidden waituntilterminated; StatusMsg: "Konfiguracja zapory sieciowej..."
; Osobna regula PORTOWA dla ham_audio.exe. Ten plik jest spakowany w bundlu
; PyInstaller i rozpakowywany przy KAZDYM starcie do losowej sciezki _MEIPASS,
; wiec regula "na program" nie zadziala (sciezka za kazdym razem inna) i zapora
; pytalaby w kolko. Regula na PORTY (9401 WS audio, 9443 WSS audio; 9400 ctrl
; slucha tylko na 127.0.0.1 i nie potrzebuje reguly)
; dziala niezaleznie od sciezki pliku. Port 9444 to polaczenie wychodzace do
; Pythona - nie wymaga reguly wejsciowej.
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""HAM RADIO CTRL Audio"""; Flags: runhidden waituntilterminated
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""HAM RADIO CTRL Audio"" dir=in action=allow protocol=TCP localport=9401,9443 enable=yes profile=any"; Flags: runhidden waituntilterminated; StatusMsg: "Konfiguracja zapory (audio)..."
; Zadanie w Harmonogramie: automatyczne odnawianie certyfikatu Let's Encrypt.
; Ustawienia zadania: (1) zadanie dziala jako SYSTEM, ktorego %APPDATA% to profil
; systemowy - bez --data nie widzialo konfiguracji DuckDNS i konczylo od razu;
; teraz dostaje folder danych uzytkownika, ktory instalowal. (2) uruchamiane
; CODZIENNIE - --gen-cert samo sprawdza date i odnawia
; dopiero gdy zostalo mniej niz 30 dni, wiec codzienny start nic nie kosztuje,
; a jedno nieudane podejscie nie oznacza juz wygasniecia. Uruchamia --gen-cert
; z najwyzszymi uprawnieniami (win-acme wymaga admina), w tle. Serwer sam
; podchwyci nowy cert przez hot-reload (bez restartu). PELNA bezobslugowosc.
; Uruchamiane tylko jesli user wybral zadanie autocert (domyslnie tak).
Filename: "{sys}\schtasks.exe"; Parameters: "/Create /TN ""HAMCTRL Cert Renewal"" /TR ""\""{app}\{#AppExeName}\"" --gen-cert --data \""{userappdata}\HAMCTRL\"""" /SC DAILY /RL HIGHEST /F /RU SYSTEM"; Flags: runhidden waituntilterminated; StatusMsg: "Konfiguracja auto-odnawiania certyfikatu..."; Tasks: autocert
; Ustawienia, ktorych schtasks nie umie: start pominiety przy wylaczonym
; komputerze jest nadrabiany, praca takze na baterii, limit 1 h.
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -Command ""Set-ScheduledTask -TaskName 'HAMCTRL Cert Renewal' -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1))"""; Flags: runhidden waituntilterminated; StatusMsg: "Konfiguracja auto-odnawiania certyfikatu..."; Tasks: autocert
; Auto-uruchomienie po instalacji USUNIETE celowo. Powodowalo blad 740
; (niezgodnosc kontekstu elevacji: instalator dziala jako admin, aplikacja
; jako asInvoker). Na roznych maszynach klubowych bylo zawodne. User uruchamia
; aplikacje ze skrotu w menu Start / na pulpicie - to dziala niezawodnie.

[UninstallRun]
; Przy deinstalacji usun zadanie odnawiania certu
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""HAMCTRL Cert Renewal"" /F"; Flags: runhidden; RunOnceId: "DelCertTask"

[UninstallRun]
; Przy deinstalacji usun regule firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""HAM RADIO CTRL"""; Flags: runhidden; RunOnceId: "DelFwRule"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""HAM RADIO CTRL Audio"""; Flags: runhidden; RunOnceId: "DelFwRuleAudio"

[UninstallDelete]
; Przy deinstalacji NIE usuwamy danych usera z APPDATA (konfiguracja, konta,
; logi QSO) - user moze chciec je zachowac. Jesli chcesz czyscic, odkomentuj:
; Type: filesandordirs; Name: "{userappdata}\HAMCTRL"

[Messages]
; Komunikat koncowy - kieruje usera do skrotu (auto-uruchomienie usuniete).
; FIX: this used to be ONE unscoped block, so it stayed in Polish even when
; the user picked "english" as the installer language - the [Languages]
; picker only translated Inno Setup's OWN stock wizard text, never this
; custom message. Split into [Messages.polish]/[Messages.english] sections
; so it actually follows the chosen language, same fix as the app's own
; startup language below.
[Messages.polish]
FinishedLabelNoIcons=Instalacja HAM RADIO CTRL zakonczona.%n%nUruchom aplikacje ze skrotu "HAM RADIO CTRL" w menu Start. Przy pierwszym uruchomieniu ustawisz haslo administratora, a nastepnie otworzy sie przegladarka z panelem.
FinishedLabel=Instalacja HAM RADIO CTRL zakonczona.%n%nUruchom aplikacje ze skrotu "HAM RADIO CTRL" w menu Start lub na pulpicie. Przy pierwszym uruchomieniu ustawisz haslo administratora, a nastepnie otworzy sie przegladarka z panelem.

[Messages.english]
FinishedLabelNoIcons=HAM RADIO CTRL installation complete.%n%nLaunch the app from the "HAM RADIO CTRL" shortcut in the Start menu. On first run you'll set the admin password, then a browser window with the panel will open.
FinishedLabel=HAM RADIO CTRL installation complete.%n%nLaunch the app from the "HAM RADIO CTRL" shortcut in the Start menu or on the desktop. On first run you'll set the admin password, then a browser window with the panel will open.

[CustomMessages]
polish.AppRunning=HAM RADIO CTRL jest uruchomiony.%n%nZamknac go teraz i zainstalowac nowa wersje?%n%nPolaczeni operatorzy zostana rozlaczeni. Upewnij sie, ze nikt wlasnie nie nadaje. Log QSO i ustawienia zostaja.
english.AppRunning=HAM RADIO CTRL is running.%n%nClose it now and install the new version?%n%nConnected operators will be disconnected. Make sure nobody is transmitting. The QSO log and settings are kept.
polish.AppClosing=Zamykanie dzialajacego HAM RADIO CTRL...
english.AppClosing=Closing the running HAM RADIO CTRL...
polish.AppStillRunning=HAM RADIO CTRL nadal dziala. Zamknij go i sprobuj ponownie.
english.AppStillRunning=HAM RADIO CTRL is still running. Close it and try again.

[Code]
function InitializeSetup(): Boolean;
begin
  Result := True;
end;

// CLOSE A RUNNING SERVER: the EXE and the _runtime folder can't
// be replaced while it runs ("DeleteFile failed; code 5"). After asking, the
// program is told to close itself (stop.request in the data folder - it ends
// any transmission and closes the QSO log, see webapp._stop_request_loop).
// Versions without that, and a stuck second process, are closed by force
// after 15 s; a committed QSO is safe on the disk in that case too.
function AppRunning(): Boolean;
var
  Code: Integer;
begin
  Result := Exec(ExpandConstant('{cmd}'),
    ExpandConstant('/C {sys}\tasklist.exe /FI "IMAGENAME eq {#AppExeName}" | {sys}\find.exe /I "{#AppExeName}"'),
    '', SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0);
end;

function WaitClosed(Seconds: Integer): Boolean;
var
  I: Integer;
begin
  for I := 1 to Seconds * 2 do
    if AppRunning() then
      Sleep(500)
    else
      Break;
  Result := not AppRunning();
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Flag: String;
  Code: Integer;
begin
  Result := '';
  // The certificate task runs the same EXE: end it first, the server is not touched
  Exec(ExpandConstant('{sys}\schtasks.exe'), '/End /TN "HAMCTRL Cert Renewal"',
    '', SW_HIDE, ewWaitUntilTerminated, Code);
  if not AppRunning() then
    Exit;
  if SuppressibleMsgBox(CustomMessage('AppRunning'), mbConfirmation, MB_YESNO, IDYES) <> IDYES then
  begin
    Result := CustomMessage('AppStillRunning');
    Exit;
  end;
  WizardForm.PreparingLabel.Caption := CustomMessage('AppClosing');
  WizardForm.PreparingLabel.Visible := True;
  WizardForm.Refresh;
  Flag := ExpandConstant('{userappdata}\HAMCTRL\stop.request');
  if DirExists(ExtractFileDir(Flag)) then
  begin
    SaveStringToFile(Flag, 'installer', False);
    WaitClosed(15);
    DeleteFile(Flag);
  end;
  if AppRunning() then
  begin
    Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM "{#AppExeName}"',
      '', SW_HIDE, ewWaitUntilTerminated, Code);
    if not WaitClosed(10) then
      Result := CustomMessage('AppStillRunning');
  end;
  Sleep(1000);   // let Windows release the files
end;

// FIX: the app's UI always started in Polish regardless of which language
// was picked in this installer's own [Languages] picker - the picker only
// ever controlled the INSTALLER's wizard text, nothing carried the choice
// through to the app itself. This writes a small marker file that
// data.py::get_cfg() reads ONCE, on the app's very first start (before
// config.json exists), to seed the server-wide default UI language - see
// the matching comment there and in index.html's inline bootstrap script.
procedure CurStepChanged(CurStep: TSetupStep);
var
  LangCode: String;
  MarkerDir: String;
  MarkerFile: String;
  RuntimeDir: String;
begin
  if CurStep = ssPostInstall then
  begin
    if ActiveLanguage() = 'polish' then
      LangCode := 'pl'
    else
      LangCode := 'en';
    MarkerDir := ExpandConstant('{userappdata}\HAMCTRL');
    ForceDirectories(MarkerDir);
    MarkerFile := MarkerDir + '\install_lang.txt';
    SaveStringToFile(MarkerFile, LangCode, False);

    // FIX.
    // hamctrl.spec uses a PERSISTENT PyInstaller onefile extraction folder
    // (runtime_tmpdir=%APPDATA%\HAMCTRL\_runtime, see its own comment there)
    // instead of a fresh %TEMP%\_MEIxxxxxx each run, specifically so a 24/7
    // server's files survive Windows' temp-cleanup. The flip side: on an
    // UPGRADE, a stale extraction from the OLD build can stick around and
    // the new EXE doesn't necessarily get a fully fresh folder. Clearing
    // this cache on every install/update forces a clean re-extraction on
    // next launch - safe, it holds zero user data (config.json/users.json/
    // qso.db live directly under %APPDATA%\HAMCTRL, untouched by this).
    RuntimeDir := ExpandConstant('{userappdata}\HAMCTRL\_runtime');
    if DirExists(RuntimeDir) then
      DelTree(RuntimeDir, True, True, True);
  end;
end;

// Przy DEINSTALACJI pytamy czy usunac dane uzytkownika (konta, konfiguracja,
// logi QSO w %APPDATA%\HAMCTRL). Domyslnie NIE - zeby reinstalacja/aktualizacja
// nie kasowala kont. User moze wybrac pelne czyszczenie.
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    DataDir := ExpandConstant('{userappdata}\HAMCTRL');
    if DirExists(DataDir) then
    begin
      if MsgBox('Czy usunac takze dane uzytkownika?' + #13#10 + #13#10 +
                'Obejmuje: konta i hasla, konfiguracje radia, logi QSO.' + #13#10 +
                'Lokalizacja: ' + DataDir + #13#10 + #13#10 +
                'TAK = pelne czyszczenie (wszystko znika)' + #13#10 +
                'NIE = zachowaj dane (przydatne przy reinstalacji)',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      begin
        DelTree(DataDir, True, True, True);
      end;
    end;
  end;
end;

