# PLN Spond API

Prywatny, eksperymentalny most API pomiędzy WordPress PLN (InfinityFree) a Spond.

## Ważne
- Biblioteka `spond` jest nieoficjalna. Spond może zmienić swoje API, a integracja przestać działać.
- Konto Spond z włączonym 2FA może nie zalogować się przez tę bibliotekę (obecnie brak obsługi TOTP).
- Nie commituj `.env`, haseł ani tokenów.
- Najpierw wdroż usługę i sprawdź `/health`. Dopiero potem dodaj dane Spond w Render Environment.

## Deploy na Render
1. Utwórz prywatne repozytorium GitHub o nazwie `pln-spond-api`.
2. Wgraj do repozytorium wszystkie pliki z tego folderu (bez `.env`; plik `.env.example` jest bezpiecznym szablonem).
3. W Render wybierz **New + -> Blueprint**, połącz GitHub i wybierz repozytorium `pln-spond-api`.
4. Render wykryje `render.yaml`. Zatwierdź utworzenie usługi `pln-spond-api` na planie Free.
5. Po udanym deployu otwórz adres `https://NAZWA-USLUGI.onrender.com/health`. Powinien zwrócić JSON ze statusem `ok`.
6. W Render otwórz usługę -> **Environment** -> **Add Environment Variable** i dodaj:
   - `PLN_API_TOKEN` – długi losowy sekret, który sam wygenerujesz.
   - `SPOND_USERNAME` – e-mail konta Spond.
   - `SPOND_PASSWORD` – hasło konta Spond.
7. Zapisz zmiany i wykonaj redeploy, jeśli Render o to poprosi.

## Endpointy
Wszystkie poza `/` i `/health` wymagają nagłówka `X-PLN-Token` z wartością `PLN_API_TOKEN`.
- `GET /health` – test działania, bez danych wrażliwych.
- `GET /groups` – grupy Spond.
- `GET /events` – wydarzenia; opcjonalnie `?group_id=...`.
- `GET /members?group_id=...` – członkowie wskazanej grupy.
- `GET /attendance?event_id=...` – szczegóły wydarzenia i dostępne dane odpowiedzi.

## Testowanie
W Render po wdrożeniu możesz otworzyć `/docs`. Wybierz endpoint, kliknij **Try it out**, wpisz wymagane parametry i dodaj nagłówek `X-PLN-Token`.

## Bezpieczeństwo
- Hasło Spond i token API trzymaj wyłącznie w Render Environment oraz w bezpiecznej konfiguracji po stronie WordPressa.
- Nie umieszczaj sekretów w JavaScript, repozytorium ani publicznych plikach.
- Przed podłączeniem do publicznego panelu PLN dodamy po stronie WordPressa autoryzację administratora/kapitana i walidację uprawnień.

## Ograniczenia bezpłatnego Render
Darmowy Web Service zasypia po 15 minutach bezczynności, a pierwsze żądanie po uśpieniu może czekać na uruchomienie. Render zastrzega, że zasoby Free są do testów i projektów hobbystycznych, nie do krytycznej produkcji. Darmowa usługa może być restartowana i ma limity użycia.


## PLN Steam Inventory (proxy przez Render)

Usługa udostępnia także dwa endpointy dla niezależnej wtyczki WordPress PLN Steam Inventory:
- `GET /steam/inventory/{steam_id}` – pobiera publiczny ekwipunek CS2 i cache'uje go przez 30 minut.
- `POST /steam/prices` – pozostawiony dla zgodności ze starszą wtyczką WordPress; zawsze zwraca pusty zestaw cen i nie wykonuje żadnych zapytań do źródeł cenowych.

Oba endpointy wymagają tego samego nagłówka `X-PLN-Token`, co endpointy Spond. Nie trzeba dodawać nowych zmiennych Environment, jeśli `PLN_API_TOKEN` jest już ustawiony.

Zapytania o ekwipunek do Steam są serializowane. Po HTTP 429 Render respektuje nagłówek `Retry-After`, a jeśli Steam go nie poda, stosuje pięciominutową przerwę. Ceny rynkowe nie są pobierane. Cache jest pamięcią procesu Render i może zostać wyczyszczony po restarcie/usypianiu usługi.

### Konfiguracja w WordPressie

Po zaktualizowaniu wtyczki PLN Steam Inventory do wersji 1.2.0 otwórz **Ustawienia → PLN Steam Inventory** i wpisz:
- adres usługi Render, np. `https://pln-spond-api.onrender.com`
- dokładnie ten sam token, który jest zapisany w Render jako `PLN_API_TOKEN`.

Połączenie Steam OpenID nadal odbywa się oficjalnie przez Steam. Pobieranie ekwipunku odbywa się przez Render. Pobieranie cen z Steam Market oraz cs2.sh i innych marketplace'ów jest całkowicie wyłączone.


### PLN Steam Inventory – język nazw przedmiotów

Endpoint ekwipunku CS2 pobiera opisy ze Steam z parametrem `l=polish`. W odpowiedzi pole `name` zachowuje nazwę rynkową przedmiotu, a pole `display_name` zawiera nazwę wyświetlaną w języku polskim. Po wdrożeniu tej wersji Render należy uruchomić odświeżenie ekwipunku w profilu, aby zastąpić poprzedni cache.

### Ceny rynkowe wyłączone

Proxy nie odpytuje Steam Market, cs2.sh ani żadnych innych źródeł cen. Endpoint `/steam/prices` pozostaje wyłącznie dla zgodności ze starszą wtyczką i zwraca puste dane. Pobieranie oraz cache ekwipunku CS2 działają niezależnie i pozostają aktywne.


## Steam Inventory – WOK primary (1.3.0)

- Ustaw `WOK_API_KEY` w Render (Environment). Nie umieszczaj klucza w GitHub ani w WordPress.
- Endpoint WordPress pozostaje bez zmian: `GET /steam/inventory/{steam_id}` z `X-PLN-TOKEN`.
- Główne źródło: `https://woksteamapi.com/steam/api/inventory` z `Authorization: Bearer ...`, `game=cs2`, `parse=0`, `group=0`, `language=polish`. Tryb `parse=0` pobiera surowe dane Steam bez wzbogacania o ceny.
- Źródło zastępcze: publiczny endpoint Steam Community, wyłącznie gdy WOK nie powiedzie się. Błędy 429 Steam uruchamiają cooldown.
- Jeśli oba źródła zawiodą, zwracany jest ostatni poprawny wynik z oznaczeniem `stale=true`, o ile istnieje.
- Lokalny cache domyślnie 24 godziny, aby ograniczyć zużycie limitu WOK Free Developer (1,000 zapytań / 30 dni). Można zmienić przez `STEAM_INVENTORY_CACHE_TTL`.
- Pobieranie cen jest wyłączone; endpoint `/steam/prices` pozostaje zgodny ze starszym pluginem i zwraca puste zestawy cen.


## 1.3.1 — WOK inventory response fix
- Uses the documented `GET /v1/inventory?steam_id=...&game=cs2&top=0` endpoint.
- Maps WOK's normalized `items[]` response into the existing PLN inventory response shape.
- Treats `ok` and `empty` as valid states; private/limited/error states trigger the existing Steam fallback.
- Drops all price/value fields before storing or returning inventory data.
- Keeps `/steam/inventory/{steam_id}`, Steam fallback, and stale-cache behavior unchanged.

Render environment:
- `WOK_API_KEY` — WOK Bearer API key.
- `WOK_BASE_URL` — optional, defaults to `https://woksteamapi.com`.
- `STEAM_INVENTORY_CACHE_TTL` — local successful inventory cache in seconds; default 86400.


## 1.3.3 — Polish CS2 names and rarity borders
- Enriches WOK inventory rows from a cached Polish CS2 item catalog (ByMykel/CSGO-API).
- Matches market names, adds localized display names, rarity labels and rarity hex colors where the catalog has a match.
- Translates common item categories to Polish.
- Catalog cache defaults to 24 hours; metadata failure never blocks inventory retrieval.
- No price fields are stored or returned.
- Optional variables: CS2_METADATA_URL and CS2_METADATA_CACHE_TTL.


## 1.3.4 — Fix CS2 rarity catalog source
- Corrects the default ByMykel catalog URL to the hosted English inventory catalog (`en/inventory.json`).
- The previous `pl/inventory.json` URL is not hosted by the upstream project and returned 404, so WOK items received only the neutral fallback rarity color.
- Rarity names and hex colors are now available for matching items; WOK remains the inventory source and the metadata catalog is cached locally.


## 1.3.5 — Exact CS2 catalogue matching
- Uses the flat `skins_not_grouped.json` catalogue, with exact Steam `market_hash_name` variants and game rarity HEX colors.
- Matches the full market name first; falls back to the base skin name only when an exact row is unavailable.
- Optional `CS2_METADATA_PL_URL` can point to a Polish catalogue generated from a ByMykel fork (`LANGUAGES=pl`); localized names override English names while rarity and HEX colors remain sourced from game data.
- The upstream hosted ByMykel API currently publishes only `en` and `zh-CN`; Polish output must be generated in a fork.
- Catalogue cache remains 30 days; inventory source remains WOK primary with Steam fallback; market price fetching remains disabled.


## PLN Training (CS2 Academy integration)

The isolated `/training/*` module stores PLN Academy snapshots and CS2 training sessions in PostgreSQL.
It does not modify the existing Spond or Steam endpoints.

Required Render environment:
- `PLN_TRAINING_TOKEN`: same secret shown in WordPress > Settings > PLN Training Bridge.
- `DATABASE_URL`: connect the Render PostgreSQL database to this web service (use its internal connection URL).

Routes (all require `X-PLN-Training-Key`):
- `GET /training/health`
- `POST /training/sync` (WordPress Bridge only)
- `POST /training/auth`
- `GET /training/assignments/{steam_id64}`
- `POST /training/session`

After deploying, set both environment variables, redeploy, then save the Render URL in WordPress and click "Synchronizuj teraz z Render".


## Automatyczne zgłoszenia treningów w PLN Academy

Aby zakończona sesja CS2 tworzyła zgłoszenie w PLN Academy, ustaw w Render zmienną `PLN_ACADEMY_CALLBACK_URL` na adres WordPress:
`https://TWOJA-DOMENA/wp-json/pln-training/v1/submit-session`

Bridge WordPress musi mieć ten sam prywatny klucz co `PLN_TRAINING_TOKEN` w Render. Klucz jest przesyłany wyłącznie nagłówkiem `X-PLN-Training-Key`. Dla `approval_mode=self` zadanie zostanie oznaczone jako `approved`; dla `approval` powstanie zgłoszenie `submitted` do akceptacji trenera. Id sesji jest deduplikowane po UUID. Brak konfiguracji callbacku nie blokuje zapisu sesji w PostgreSQL.


## PLN Medal.tv – automatyczny import klipów z profilu

Moduł `medal.py` udostępnia endpoint:
- `GET /medal/profile-clips/{username}` – odczytuje do 20 publicznych klipów z profilu `https://medal.tv/u/{username}`.
- Opcjonalny parametr `?refresh=true` pomija lokalny cache.
- Wymaga tego samego nagłówka `X-PLN-Token` i zmiennej `PLN_API_TOKEN`, które są już używane przez Spond i Steam. Nie dodawaj osobnego tokenu ani nowej usługi Render.
- Wyniki są cache'owane domyślnie przez 15 minut (`MEDAL_PROFILE_CACHE_TTL`).
- Moduł używa Playwright/Chromium, ponieważ lista klipów Medal jest renderowana po stronie przeglądarki.

### Wdrożenie Medal
`requirements.txt` zawiera zależność Playwright, a `render.yaml` instaluje Chromium w istniejącym buildzie. Po pushu do GitHub Render powinien automatycznie wykonać deploy. Po udanym deployu endpoint można sprawdzić w `/docs`; wywołanie wymaga nagłówka `X-PLN-Token`.

Uwaga: importer odczytuje wyłącznie klipy publicznie widoczne na profilu. Medal może zmienić strukturę strony lub ograniczyć automatyczne odczyty; w takim przypadku endpoint zwróci błąd zamiast tworzyć fikcyjne wyniki.


## Medal.tv — instalacja Chromium na Render

Moduł Medal używa Playwright w trybie headless. Build instaluje same binaria Chromium
poleceniem `python -m playwright install chromium`. Celowo nie używamy `--with-deps`,
ponieważ ta opcja próbuje instalować pakiety systemowe przez apt/su i może kończyć się
błędem uprawnień na natywnym środowisku Render.

Jeśli po udanym buildzie log uruchomienia zgłosi brak bibliotek współdzielonych
Chromium, należy przełączyć usługę na Docker runtime z obrazem Playwright zawierającym
zależności systemowe; nie należy przywracać `--with-deps` do buildCommand.
