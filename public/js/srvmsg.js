/**
 * srvmsg.js - English versions of the server's messages.
 * The server always speaks Polish; with the English interface the texts are
 * swapped here, in one place: for every /api answer (Response.json below) and
 * every WebSocket message (ws.js / mobile.js call SrvMsg.tr).
 * {} = a variable part, in the same order in both languages. A message that is
 * not listed is shown as it came. test_server_messages.py checks the list.
 */
window.SrvMsg = (function () {
'use strict';

const EN = {
  // login, accounts
  'Błędne dane logowania': 'Wrong username or password',
  'Wymagane logowanie': 'Please log in',
  'Brak autoryzacji': 'Please log in',
  'Nie jestes zalogowany': 'You are not logged in',
  'Sesja logowania wygasla - zaloguj sie ponownie': 'The login session has expired - log in again',
  'Za duzo nieudanych prob. Sprobuj ponownie za {} min.': 'Too many failed attempts. Try again in {} min.',
  'Zly kod': 'Wrong code',
  'Zly kod - sprobuj jeszcze raz': 'Wrong code - try again',
  'Zle haslo': 'Wrong password',
  'Złe stare hasło': 'Wrong old password',
  'Hasło min. 8 znaków': 'Password: at least 8 characters',
  'Haslo musi miec minimum 8 znakow': 'The password must have at least 8 characters',
  'Haslo zostalo zmienione — mozesz sie zalogowac': 'Password changed — you can log in now',
  'Jesli konto istnieje i ma email — link zostal wyslany': 'If the account exists and has an e-mail address, a link has been sent',
  'Link resetowania jest nieprawidlowy lub wygasl (wazny 1h)': 'The reset link is invalid or has expired (valid for 1 h)',
  'Uzytkownik nie istnieje': 'No such user',
  'Brak konta': 'No such account',
  'Tylko admin': 'Admin only',
  'tylko admin': 'admin only',
  'Najpierw wybierz sposob (aplikacja / e-mail)': 'First choose the method (app / e-mail)',
  'Nieznana akcja': 'Unknown action',
  'Nie udalo sie wyslac kodu: {}': 'Could not send the code: {}',
  'Nie udalo sie wyslac kodu e-mail: {}': 'Could not send the e-mail code: {}',
  'konto nie ma adresu e-mail': 'the account has no e-mail address',
  'Znak wywolawczy: tylko litery, cyfry i /': 'Callsign: letters, digits and / only',
  'Znak wywolawczy: tylko litery, cyfry i / (max 16)': 'Callsign: letters, digits and / only (max 16)',
  'Lokator: tylko litery i cyfry': 'Locator: letters and digits only',
  'Lokator: tylko litery i cyfry (max 8)': 'Locator: letters and digits only (max 8)',
  'Nazwa uzytkownika: 1-32 znakow, tylko litery, cyfry, . _ -': 'Username: 1-32 characters, only letters, digits, . _ -',
  'Nieprawidlowa rola (admin/operator/viewer)': 'Invalid role (admin/operator/viewer)',
  'Nie można usunąć ostatniego aktywnego admina': 'The last active admin cannot be deleted',
  'Nie można odebrać roli admina ostatniemu aktywnemu adminowi': 'The last active admin cannot lose the admin role',
  'Nie można dezaktywować ostatniego aktywnego admina': 'The last active admin cannot be deactivated',
  'Brak uid': 'Missing user id',
  // permissions
  'Brak uprawnien': 'No permission',
  'Brak uprawnień': 'No permission',
  'Brak uprawnien (log QSO)': 'No permission (QSO log)',
  'Brak uprawnien (CW)': 'No permission (CW)',
  'Brak uprawnien (rotator)': 'No permission (rotator)',
  'Brak uprawnien (ustawienia serwera)': 'No permission (server settings)',
  'Brak uprawnien (PA reset)': 'No permission (PA reset)',
  // who has the radio
  'Widz nie moze sterowac radiem': 'A viewer cannot control the radio',
  'Widz nie moze przejac radia': 'A viewer cannot take over the radio',
  "Najpierw przejmij TRX (przycisk 'PRZEJMIJ TRX' w panelu OPERATORZY)": "Take over the TRX first ('TAKE OVER TRX' button in the OPERATORS panel)",
  'Najpierw przejmij radio (kliknij PRZEJMIJ TRX)': 'Take over the radio first (click TAKE OVER TRX)',
  'TRX jest w rekach: {}': 'The TRX is held by {}',
  'Tylko osoba trzymajaca TRX': 'Only for the operator holding the TRX',
  'Tylko osoba trzymajaca TRX moze zatrzymac nadawanie': 'Only the operator holding the TRX can stop the transmission',
  'Radio zajete przez {}. Popros o zwolnienie.': 'The radio is held by {}. Ask them to release it.',
  'Radio zajete przez {} — poproś o dostęp': 'The radio is held by {} — ask for access',
  'Radio zajete przez {} — tylko on moze sterowac nadawaniem': 'The radio is held by {} — only they can control transmitting',
  'Nie masz aktywnej blokady radia': 'You are not holding the radio',
  'Juz masz radio': 'You already have the radio',
  'Prosba wyslana': 'Request sent',
  '{} prosi o dostep do radia': '{} asks for access to the radio',
  'Tylko aktywny operator lub admin moze odrzucic prosbe': 'Only the active operator or an admin can decline a request',
  'Admin wymusil zwolnienie radia (bylo: {})': 'An admin released the radio (it was held by {})',
  '✓ Radio zwolnione przez {}': '✓ Radio released by {}',
  'Radio zwolnione automatycznie ({} — przekroczono czas bezczynnosci {} min)': 'Radio released automatically ({} — idle for more than {} min)',
  'Zakres: 1-480 min': 'Range: 1-480 min',
  '⛔ Ta funkcja jest niedostepna dla obserwatora. Mozesz zmieniac tylko czestotliwosc, tryb i pasmo. Popros admina o role operatora.':
    '⛔ Not available for a viewer. You can only change frequency, mode and band. Ask the admin for the operator role.',
  '⛔ Nadawanie niedostepne dla obserwatora (viewer).': '⛔ Transmitting is not available for a viewer.',
  // transmitting
  '⛔ PTT wyłączone — {}': '⛔ PTT switched off — {}',
  'operator oddał radio': 'the operator released the radio',
  'utracono połączenie z operatorem': 'connection to the operator lost',
  'aktualizacja serwera': 'server update',
  'Serwer jest wyłączany na czas aktualizacji': 'The server is shutting down for an update',
  '✓ Radio potwierdziło koniec nadawania': '✓ The radio confirmed the end of transmission',
  '⚠ UWAGA: radio nie potwierdza wyłączenia PTT — może nadal nadawać! Sprawdź radio.':
    '⚠ WARNING: the radio does not confirm PTT off — it may still be transmitting! Check the radio.',
  '⛔ Nadawanie przerwane: SWR {} (limit {}:1) — sprawdź antenę / tuner': '⛔ Transmission stopped: SWR {} (limit {}:1) — check the antenna / tuner',
  '⚠ Watchdog TX: {}s do auto-off': '⚠ TX watchdog: {}s to auto-off',
  '⛔ Watchdog TX: PTT wylaczony automatycznie po {}s': '⛔ TX watchdog: PTT switched off automatically after {}s',
  '⛔ PTT niedostepny (brak uprawnien)': '⛔ PTT not available (no permission)',
  '⛔ PTT niedostępny dla tego radia (sprawdź panel funkcji radia)': '⛔ PTT not available for this radio (check the radio functions panel)',
  '⛔ PTT zablokowany — radio ma {}': '⛔ PTT blocked — the radio is held by {}',
  '⛔ Mikrofon TX niedostepny (brak uprawnien PTT)': '⛔ TX microphone not available (no PTT permission)',
  'TX zablokowany — pasmo niedozwolone przez admina': 'TX blocked — band not allowed by the admin',
  '⛔ TX zablokowany — pasmo niedozwolone przez admina': '⛔ TX blocked — band not allowed by the admin',
  '⛔ FT8 TX zablokowany — pasmo niedozwolone przez admina': '⛔ FT8 TX blocked — band not allowed by the admin',
  '⛔ FT8 TX zablokowany — radio ma {}': '⛔ FT8 TX blocked — the radio is held by {}',
  '⛔ TX zablokowany — split cross-band ({} RX / {} TX). Wylacz split lub ustaw VFO-B na to samo pasmo.':
    '⛔ TX blocked — cross-band split ({} RX / {} TX). Switch split off or set VFO-B to the same band.',
  'CW TX zablokowany — split cross-band ({} RX / {} TX). Wylacz split lub ustaw VFO-B na to samo pasmo.':
    'CW TX blocked — cross-band split ({} RX / {} TX). Switch split off or set VFO-B to the same band.',
  '⛔ FT8/FT4 TX zablokowany — split cross-band ({} RX / {} TX). Wylacz split.': '⛔ FT8/FT4 TX blocked — cross-band split ({} RX / {} TX). Switch split off.',
  '⛔ TUNE zablokowany — split cross-band ({} RX / {} TX)': '⛔ TUNE blocked — cross-band split ({} RX / {} TX)',
  '⛔ TUNE niedostepny (brak uprawnien)': '⛔ TUNE not available (no permission)',
  '⛔ TUNE: trwa nadawanie — najpierw je zatrzymaj': '⛔ TUNE: a transmission is in progress — stop it first',
  '⛔ TUNE: nie udało się otworzyć karty dźwiękowej TX': '⛔ TUNE: could not open the TX sound card',
  '⛔ TUNE: radio nie potwierdziło nadawania': '⛔ TUNE: the radio did not confirm transmitting',
  '⛔ CQ zatrzymane - radio nie odpowiada': '⛔ CQ stopped - the radio is not responding',
  'Nie udalo sie uruchomic audio TX': 'Could not start TX audio',
  'Wlacz najpierw Auto-Sequencing': 'Switch Auto-Sequencing on first',
  'Brak callTo/callDe/report': 'Missing callTo/callDe/report',
  '🛑 WSJT-X zatrzymany automatycznie ({})': '🛑 WSJT-X stopped automatically ({})',
  'oddanie radia': 'radio released',
  'rozłączenie sesji': 'session closed',
  'UDP monitor aktywny (port {})': 'UDP monitor active (port {})',
  'UDP monitor zatrzymany': 'UDP monitor stopped',
  // CW, voice keyer
  'CW zablokowany — radio ma {}': 'CW blocked — the radio is held by {}',
  'CW zablokowany — najpierw przejmij radio': 'CW blocked — take over the radio first',
  'CW zajete — trwa nadawanie, poczekaj': 'CW busy — transmission in progress, please wait',
  'Pusty tekst': 'Empty text',
  'Nieznana metoda': 'Unknown method',
  'Brak nagrania': 'No recording',
  'Brak nagrania w F{}': 'No recording in F{}',
  'Brak nagrania — najpierw uruchom zapis': 'No recording — start recording first',
  'Brak nagrania - najpierw nadaj cos przez PTT': 'No recording - transmit something with PTT first',
  'Nagranie za dlugie (max {} s)': 'The recording is too long (max {} s)',
  'Zly plik: {}': 'Bad file: {}',
  'Zly numer': 'Bad number',
  'tylko 16-bit PCM WAV': '16-bit PCM WAV only',
  'nieobslugiwany format WAV': 'unsupported WAV format',
  // radio functions
  '⛔ Zmiana czestotliwosci niedostepna (brak uprawnien)': '⛔ Changing the frequency is not available (no permission)',
  '⛔ Zmiana częstotliwości niedostępna dla tego radia': '⛔ Changing the frequency is not available for this radio',
  '⛔ Zmiana trybu niedostepna (brak uprawnien)': '⛔ Changing the mode is not available (no permission)',
  '⛔ Zmiana trybu niedostępna dla tego radia': '⛔ Changing the mode is not available for this radio',
  '⛔ Zmiana pasma niedostepna (brak uprawnien)': '⛔ Changing the band is not available (no permission)',
  '⛔ Zmiana pasma niedostępna dla tego radia': '⛔ Changing the band is not available for this radio',
  '⛔ Zmiana VFO-B niedostepna (brak uprawnien)': '⛔ Changing VFO-B is not available (no permission)',
  '⛔ Zmiana VFO-B niedostępna dla tego radia': '⛔ Changing VFO-B is not available for this radio',
  '⛔ Wybor VFO niedostepny (brak uprawnien)': '⛔ VFO selection not available (no permission)',
  '⛔ Wybór VFO niedostępny dla tego radia': '⛔ VFO selection not available for this radio',
  '⛔ Operacja VFO niedostepna (brak uprawnien)': '⛔ VFO operation not available (no permission)',
  '⛔ Operacja VFO niedostępna dla tego radia': '⛔ VFO operation not available for this radio',
  '⛔ Split niedostępny dla tego radia': '⛔ Split not available for this radio',
  '⛔ Preamp niedostępny dla tego radia': '⛔ Preamp not available for this radio',
  '⛔ Attenuator niedostępny dla tego radia': '⛔ Attenuator not available for this radio',
  '⛔ Tuner niedostępny dla tego radia': '⛔ Tuner not available for this radio',
  '⛔ Autotune niedostępny dla tego radia': '⛔ Autotune not available for this radio',
  '⛔ Regulacja mocy TX niedostępna dla tego radia': '⛔ TX power control not available for this radio',
  'Tuner: autotune w trakcie...': 'Tuner: autotune in progress...',
  '⛔ QSY zablokowany — pasmo niedozwolone przez admina': '⛔ QSY blocked — band not allowed by the admin',
  '⛔ QSY nieudany — radio nie potwierdzilo zmiany na {} MHz (sprobuj ponownie)': '⛔ QSY failed — the radio did not confirm the change to {} MHz (try again)',
  '⚠ Nie udało się ustawić {}': '⚠ Could not set {}',
  '⚠️ Radio nie odpowiada po włączeniu — sprawdź zasilanie': '⚠️ The radio does not respond after power-on — check the power supply',
  '⚠️ Waterfall nie wrócił po włączeniu radia — sprawdź czy na ekranie radia widać SCOPE':
    '⚠️ The waterfall did not come back after power-on — check that the radio screen shows SCOPE',
  'Nieznane ustawienie: {}': 'Unknown setting: {}',
  'Radio odrzucilo komende (NG) lub nie odpowiedzialo': 'The radio rejected the command (NG) or did not answer',
  'Radio nie potwierdzilo ustawienia USB Keying (zobacz log [civ] USB Keying)': 'The radio did not confirm the USB Keying setting (see log: [civ] USB Keying)',
  'Radio nie potwierdzil zmiany spanu na {} Hz (zobacz log [civ] scope span)': 'The radio did not confirm the span change to {} Hz (see log: [civ] scope span)',
  'Radio nie potwierdzilo zmiany trybu wodospadu na {} (zobacz log [civ] scope mode)': 'The radio did not confirm the scope mode change to {} (see log: [civ] scope mode)',
  'set_usb_keying niedostepne w tym profilu': 'set_usb_keying not available in this profile',
  'set_scope_span niedostepne w tym profilu': 'set_scope_span not available in this profile',
  'set_scope_mode niedostepne w tym profilu': 'set_scope_mode not available in this profile',
  'Scope dostępny tylko dla radia ze scope (IC-7300/7610/705...) w trybie bezpośrednim CI-V. Wybierz taki model i połącz.':
    'The scope works only with a radio that has one (IC-7300/7610/705...) in direct CI-V mode. Select such a model and connect.',
  'Radio nie jest w trybie CI-V (Hamlib/sim)': 'The radio is not in CI-V mode (Hamlib/sim)',
  'Radio w trybie symulacji — brak fizycznego CI-V': 'Radio in simulation mode — no physical CI-V',
  'CI-V odpowiada, freq={} MHz': 'CI-V responds, freq={} MHz',
  'Blad CI-V: {}': 'CI-V error: {}',
  'Linia musi byc DTR lub RTS': 'The line must be DTR or RTS',
  // values
  'Nieprawidlowa wartosc': 'Invalid value',
  'Nieprawidlowa wartosc span_hz': 'Invalid span_hz value',
  'Nieprawidlowa wartosc mode': 'Invalid mode value',
  'value musi byc 0-4': 'value must be 0-4',
  'mode musi byc 0 (Center) lub 1 (Fixed)': 'mode must be 0 (Center) or 1 (Fixed)',
  'Nieprawidlowa struktura': 'Invalid structure',
  'relays musi byc lista': 'relays must be a list',
  'ports musi byc lista': 'ports must be a list',
  'max 16 portow': 'max 16 ports',
  'Nieznany endpoint: {} {}': 'Unknown endpoint: {} {}',
  'Nieznany format': 'Unknown format',
  'Nie znaleziono': 'Not found',
  'Brak danych': 'No data',
  'Brak konfiguracji': 'Not configured',
  // rotator, relays, amplifier
  'Rotator zablokowany — radio ma {}': 'Rotator blocked — the radio is held by {}',
  'Rotator zablokowany — najpierw przejmij radio': 'Rotator blocked — take over the radio first',
  'Rotator nie znaleziony': 'Rotator not found',
  'Nie udało się wysłać STOP do rotora (port nie odpowiada)': 'Could not send STOP to the rotator (the port does not respond)',
  'Kontroler przekaznikow niepodlaczony': 'Relay controller not connected',
  'Nieprawidlowy id przekaznika': 'Invalid relay id',
  'Brak dostepu do tego przekaznika': 'No access to this relay',
  'Przekaznik nieskonfigurowany': 'Relay not configured',
  'Modul sosny_controller niedostepny (brak pyserial?)': 'The sosny_controller module is not available (pyserial missing?)',
  'Sterownik PA niedostepny': 'PA controller not available',
  'Reset odrzucony — trwa nadawanie (PTT)': 'Reset refused — transmission in progress (PTT)',
  'Pro Mini nie odpowiada na {} (sprawdz kabel/port)': 'Pro Mini does not respond on {} (check the cable/port)',
  // DX cluster
  'DX Cluster niedostepny': 'DX Cluster not available',
  'DX Cluster niedostępny': 'DX Cluster not available',
  'Skonfiguruj adres serwera i login': 'Set the server address and login first',
  'Brak komendy': 'No command',
  'Nieprawidłowy znak (litery, cyfry, /)': 'Invalid callsign (letters, digits, /)',
  'Nieprawidłowa częstotliwość': 'Invalid frequency',
  'Częstotliwość poza zakresem (1.8 MHz – 1.3 GHz)': 'Frequency out of range (1.8 MHz – 1.3 GHz)',
  'Brak połączenia z klastrem — połącz się najpierw': 'Not connected to the cluster — connect first',
  'Brak adresu hosta': 'No host address',
  'Nieprawidlowy port': 'Invalid port',
  'Port {} niedozwolony dla DX Cluster': 'Port {} is not allowed for the DX Cluster',
  'Nie mozna rozwiazac adresu {}: {}': 'Cannot resolve the address {}: {}',
  'Adres {} ({}) wskazuje na siec prywatna/lokalna - zablokowane': 'The address {} ({}) points to a private/local network - blocked',
  'Brak uzywalnego adresu dla {}': 'No usable address for {}',
  'brak danych z serwera - polaczenie martwe': 'no data from the server - dead connection',
  // log, Cloudlog, ClubLog, callbook
  'Brak QSO': 'No QSOs',
  'QSO nie znalezione': 'QSO not found',
  'Brak znaku': 'No callsign',
  'Nie znaleziono znaku': 'Callsign not found',
  'Skonfiguruj QRZ.com lub HamQTH w USTAWIENIACH': 'Set up QRZ.com or HamQTH in SETTINGS',
  'Brak danych QSO lub konfiguracji': 'QSO data or configuration missing',
  'Podaj adres i API Key': 'Enter the address and the API key',
  'Odpowiedz nie jest JSON — sprawdz adres Cloudloga': 'The answer is not JSON — check the Cloudlog address',
  'Połączono. Profile stacji: {}': 'Connected. Station profiles: {}',
  'Cloudlog: {}': 'Cloudlog says: {}',
  'błędny klucz': 'wrong key',
  'Brak profili stacji — utwórz Station Location w Cloudlogu': 'No station profiles — create a Station Location in Cloudlog',
  'Błędny API Key': 'Wrong API key',
  '404 — sprawdź adres (bez /index.php na końcu), np. https://log.example.com': '404 — check the address (without /index.php at the end), e.g. https://log.example.com',
  '⚠ {}: QSO z {} nie zostało przyjęte ({})': '⚠ {}: the QSO with {} was not accepted ({})',
  '⚠ {}: błędne dane logowania — QSO czekają na wysłanie, popraw je w USTAWIENIACH': '⚠ {}: wrong login data — the QSOs are waiting to be sent, correct it in SETTINGS',
  '⚠ Nie udało się zapisać QSO z {} do bazy — zachowane w pliku, serwer dopisze je do logu':
    '⚠ The QSO with {} could not be saved to the database — it is kept in a file, the server will add it to the log',
  // backup
  'config': 'settings',
  'users': 'accounts',
  'log QSO (+{} nowych, {} juz bylo, {} pominietych)': 'QSO log (+{} new, {} already there, {} skipped)',
  'Przywrocono. Zrestartuj serwer aby zastosowac wszystkie zmiany.': 'Restored. Restart the server to apply all changes.',
  'Nieprawidlowy format backupu': 'Invalid backup format',
  'Backup nie zawiera config, users ani logu QSO': 'The backup contains no settings, accounts or QSO log',
  'Nie udalo sie odczytac logu QSO: {}': 'Could not read the QSO log: {}',
  'Nic nie zmieniono - nie udalo sie zrobic kopii: {}': 'Nothing was changed - could not make a safety copy: {}',
  'Log nie zostal skasowany - nie udalo sie zrobic kopii: {}': 'The log was not deleted - could not make a safety copy: {}',
  'QSO nie zostalo skasowane - nie udalo sie zrobic kopii: {}': 'The QSO was not deleted - could not make a safety copy: {}',
  'Nie ma takiej kopii': 'No such copy',
  'Baza logu QSO jest uszkodzona': 'The QSO log database is damaged',
  'Kopia nie przeszla kontroli': 'The copy failed the check',
  // alerts (station log)
  'Radio nie potwierdza wyłączenia PTT - może nadal nadawać': 'The radio does not confirm PTT off - it may still be transmitting',
  'Ochrona SWR przerwała nadawanie: SWR {} na {} MHz (operator {})': 'SWR protection stopped the transmission: SWR {} on {} MHz (operator {})',
  'SWR {} na {} MHz': 'SWR {} on {} MHz',
  'Utracono połączenie z radiem (CI-V / port COM) - od ponad minuty': 'Connection to the radio lost (CI-V / COM port) - for over a minute',
  'Silnik audio (ham_audio) nie odpowiada od ponad minuty - brak dźwięku i dekodowania FT8': 'The audio engine (ham_audio) has not responded for over a minute - no sound and no FT8 decoding',
  'Karta dźwiękowa RX niedostępna od ponad minuty - brak odsłuchu; serwer próbuje ją otworzyć co 5 s': 'RX sound card unavailable for over a minute - no receive audio; the server tries to open it every 5 s',
  'Certyfikat HTTPS wygasa za {} dni ({})': 'The HTTPS certificate expires in {} days ({})',
  'Test alarmów HAMCTRL (wysłał {})': 'HAMCTRL alert test (sent by {})',
  'Log QSO nagle zmalał: jest {} łączności, poprzednio było {}. Kopie są w ADMIN -> BACKUP': 'The QSO log suddenly shrank: {} contacts now, {} before. The copies are in ADMIN -> BACKUP',
  'Nie udało się zrobić kopii logu QSO: {}': 'Could not make a copy of the QSO log: {}',
  'przez {}': 'by {}',
  // server settings, e-mail
  'SMTP niekompletny (host/user/haslo)': 'SMTP incomplete (host/user/password)',
  'Brak hosta SMTP w konfiguracji': 'No SMTP host in the configuration',
  'Brak uzytkownika SMTP w konfiguracji': 'No SMTP user in the configuration',
  'Brak hasla SMTP — zapisz konfiguracje SMTP z haslem': 'No SMTP password — save the SMTP configuration with a password',
  "Podaj adres email docelowy w polu 'EMAIL TESTOWY — WYŚLIJ NA'": "Enter the target address in the 'TEST E-MAIL — SEND TO' field",
  '✓ Email testowy wysłany do {}': '✓ Test e-mail sent to {}',
  '✗ Błąd: {}': '✗ Error: {}',
  'Brak adresow: zaden aktywny admin nie ma wpisanego e-maila': 'No addresses: no active admin has an e-mail address',
  'Nie udalo sie wyslac do: {}': 'Could not send to: {}',
  'GITHUB_REPO nie skonfigurowany': 'GITHUB_REPO not configured',
  'Zly format lokatora (np. JO72 lub JO72AB)': 'Bad locator format (e.g. JO72 or JO72AB)',
  'Porty muszą być unikalne': 'The ports must be unique',
  'Port {} poza zakresem 1024-65535': 'Port {} out of range 1024-65535',
  '✓ Konfiguracja zapisana i serwery zrestartowane': '✓ Configuration saved and servers restarted',
  '✓ Konfiguracja zapisana — zrestartuj serwer aby zastosować': '✓ Configuration saved — restart the server to apply',
  '✓ Zapisano — restart wymagany ({})': '✓ Saved — restart required ({})',
  'psutil niedostepny': 'psutil not available',
  'WebRTC niedostepne na serwerze': 'WebRTC not available on the server',
  'Silnik DeepCW niedostepny': 'DeepCW engine not available',
  'Silnik DeepCW niedostepny (brak pakietu onnxruntime)': 'DeepCW engine not available (onnxruntime package missing)',
  'silnik niedostepny': 'engine not available',
  // sound card
  "Karta RX '{}' niedostepna - uzyto domyslnej": "RX sound card '{}' not available - using the default one",
  'Zmiana karty nie powiodla sie': 'Changing the sound card failed',
};

const FIELDS = ['msg', 'message', 'error', 'reason', 'warning', 'text'];
const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const patterns = Object.keys(EN).filter(k => k.includes('{}'))
  .sort((a, b) => b.length - a.length)          // the most specific first
  .map(k => [new RegExp('^' + k.split('{}').map(esc).join('([\\s\\S]*?)') + '$'), EN[k]]);

function text(s) {
  if (typeof s !== 'string' || !s || document.documentElement.lang !== 'en') return s;
  if (Object.prototype.hasOwnProperty.call(EN, s)) return EN[s];
  for (const [re, en] of patterns) {
    const m = re.exec(s);
    if (m) { let i = 1; return en.replace(/\{\}/g, () => text(m[i++])); }
  }
  return s;
}

/** Translate the readable fields of a server message, in place. */
function tr(d) {
  if (!d || typeof d !== 'object' || document.documentElement.lang !== 'en') return d;
  if (/^(chat|cw|deepcw)/.test(d.type || '')) return d;      // somebody's own words
  for (const f of FIELDS) if (typeof d[f] === 'string') d[f] = text(d[f]);
  if (Array.isArray(d.restored)) d.restored = d.restored.map(text);
  return d;
}

const json = Response.prototype.json;
Response.prototype.json = async function () {
  const d = await json.call(this);
  return String(this.url || '').includes('/api/') ? tr(d) : d;
};

return { text, tr };
})();
