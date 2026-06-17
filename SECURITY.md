# Security

This tool stores local authentication material so it can run without asking for login codes every time.

Never commit or share:

- `.spotify_token.json`
- `.telegram_preview_cache.session`
- `*.session`
- `cache_db.json`
- `.env`
- downloaded preview files

If a Telegram session file leaks, revoke it from Telegram's active sessions and create a new one.

If a Spotify token leaks, remove the app's access from your Spotify account settings and run `spotify-login` again.
