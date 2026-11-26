# Price alerts template

Read README.md. Python 3.12, standard library only, main.py and requirements.txt
at repository root. Long polling only, BOT_TOKEN from environment, files only
under DATA_DIR (default /data). No web server or inbound ports.

Keep all exchange operations public GET to the fixed Bybit Spot ticker endpoint.
No trading, private API keys, alternative proxies/regions, or arbitrary user URLs.
Do not log Telegram request URLs or tokens. Owner is bound by OWNER_ID when set,
otherwise first private /start;
every subsequent command must check ownership.

Run `python -m unittest discover -s tests -v`. Tests must not contact Telegram
or place orders. Never run a second live poller on an existing production token.
