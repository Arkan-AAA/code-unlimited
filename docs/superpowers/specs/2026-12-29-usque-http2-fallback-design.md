# Автоматический fallback usque на HTTP/2 при блокировке QUIC/SNI

## Зачем

В сетях, где провайдер режет QUIC или TLS SNI `consumer-masque.cloudflareclient.com`,
usque не может установить MASQUE-туннель: порт 40001 слушает, но egress-проверка
никогда не проходит. Проверено на Windows-машине: `usque http-proxy --http2 -s
cloudflare.com` поднимает туннель и даёт `warp=on`.

## Что делаем

- По умолчанию всё как раньше: usque запускается по QUIC без `-s`.
- Если daemon в автоматическом режиме несколько раз не может получить IPv6 WARP
  egress и в логе usque есть сетевая ошибка (`network is unreachable`,
  `no recent network activity`) или уже была неудачная попытка repair, daemon
  переключает usque на `--http2 -s cloudflare.com`, перезапускает его и
  запоминает режим `usque_transport=http2` в `guard/state.json`.
- Fallback проверяется в трёх местах: стартовая проверка egress, `repair()` и
  `_hop_once()`.
- После переключения daemon больше не возвращается на QUIC сам; HTTP/2 работает
  и на обычных сетях.

## Чего не делаем

- Ручной настройки транспорта/SNI через CLI или `config.json` в этой итерации нет.
- Автоматического возврата с HTTP/2 на QUIC нет.

## Изменения

- `app/code_unlimited/usque.py`: константы `TRANSPORT_HTTP2`, `HTTP2_SNI`;
  `UsqueProcess.set_transport()`; `command()` добавляет `--http2` и `-s <sni>`
  для HTTP/2-режима (по умолчанию SNI `cloudflare.com`).
- `app/code_unlimited/state.py`: поле `usque_transport` в состоянии.
- `app/code_unlimited/daemon.py`: чтение/сохранение транспорта, применение к
  usque, переключение при сетевых сбоях, поле `usque_transport` в `status()`.
- Тесты: команда usque, состояние, fallback в startup/repair/hop.
- `README.md`: короткая заметка о fallback в разделе «Если что-то пошло не так».
