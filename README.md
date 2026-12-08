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
   - `CS2SH_API_KEY` – opcjonalny klucz API z cs2.sh; używany wyłącznie jako awaryjne źródło cen, gdy Steam nie zwróci ceny.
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
- `POST /steam/prices` – pobiera maksymalnie 5 brakujących cen rynkowych w EUR na jedno wywołanie; ceny są cache'owane przez 12 godzin.

Oba endpointy wymagają tego samego nagłówka `X-PLN-Token`, co endpointy Spond. Nie trzeba dodawać nowych zmiennych Environment, jeśli `PLN_API_TOKEN` jest już ustawiony.

Zapytania do Steam są serializowane. Po HTTP 429 Render respektuje `Retry-After`, a jeśli Steam go nie poda, stopniowo wydłuża przerwę od 15 minut do maksymalnie 24 godzin. Nie ma automatycznego obchodzenia limitów ani agresywnych ponowień. Cache jest pamięcią procesu Render i może zostać wyczyszczony po restarcie/usypianiu usługi.

### Konfiguracja w WordPressie

Po zaktualizowaniu wtyczki PLN Steam Inventory do wersji 1.2.0 otwórz **Ustawienia → PLN Steam Inventory** i wpisz:
- adres usługi Render, np. `https://pln-spond-api.onrender.com`
- dokładnie ten sam token, który jest zapisany w Render jako `PLN_API_TOKEN`.

Połączenie Steam OpenID nadal odbywa się oficjalnie przez Steam. Pobieranie ekwipunku i cen rynkowych odbywa się przez Render.


### PLN Steam Inventory – język nazw przedmiotów

Endpoint ekwipunku CS2 pobiera opisy ze Steam z parametrem `l=polish`. W odpowiedzi pole `name` zachowuje angielską nazwę rynkową do dopasowania cen, a pole `display_name` zawiera nazwę wyświetlaną w języku polskim. Po wdrożeniu tej wersji Render należy uruchomić odświeżenie ekwipunku w profilu, aby zastąpić poprzedni cache.

### Awaryjne źródło cen CS2

Jeśli Steam nie zwróci ceny (np. brak notowania lub HTTP 429), API może pobrać cenę z cs2.sh. W Render → Environment dodaj `CS2SH_API_KEY` z kluczem uzyskanym w cs2.sh. Usługa odpytuje maksymalnie pięć brakujących przedmiotów na synchronizację, wybiera najniższą dostępną cenę sprzedaży spośród Skinport, CSFloat, Youpin, BUFF i C5Game, zapisuje źródło oraz cache na 10 minut. Ceny Steam nadal mają pierwszeństwo i cache 12 godzin. Bez `CS2SH_API_KEY` dotychczasowe działanie Steam pozostaje bez zmian.


## Zmiany 1.2.5
- Po HTTP 429 stosowany jest narastający backoff (5 min, 10 min, 20 min itd., maksymalnie 6 godzin), chyba że Steam poda własny `Retry-After`.
- Przy odświeżaniu ekwipunku, jeśli istnieje wcześniejszy zapis, API zwraca go jako dane nieaktualne zamiast ukrywać ekwipunek z powodu HTTP 429.
- Pusty cache nadal powoduje rzeczywistą próbę pobrania ze Steam; jeśli Steam odrzuci żądanie, API nie omija ograniczenia dostawcy.
