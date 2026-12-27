# Sound Guard

Защищает от soundpad'ов и громких звуков в Discord (macOS):

1. **Не слышишь звук.** Звук Discord идёт через BlackHole в этот скрипт и только потом в наушники.
   Лимитер смотрит на 5 мс вперёд и срезает пики до того, как они прозвучат; при громком звуке
   вывод сразу полностью глушится.
2. **Авто-мьют.** Через локальный Discord RPC определяется, кто говорил в этот момент, и он получает
   локальный мьют (как «Отключить звук» в меню по ПКМ — слышишь его только ты).
3. **Уведомление.** Уведомление macOS + строка в консоли.

## Установка

```sh
python3.12 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env   # вписать client id/secret своего приложения с https://discord.com/developers
```

В приложении на developer portal в OAuth2 → Redirects должен быть `http://localhost`.

Discord → Настройки → Голос и видео → **Устройство вывода: BlackHole 2ch**.
Системный вывод macOS оставь на наушниках (или укажи `OUTPUT_DEVICE` в `config.py`).

## Запуск

```sh
venv/bin/python main.py          # защита
venv/bin/python main.py meter    # индикатор уровня — подобрать пороги в config.py
venv/bin/python main.py unmute   # снять мьют со всех в текущем канале
```

Пока скрипт не запущен, Discord будет звучать в BlackHole, то есть ты его не услышишь.
