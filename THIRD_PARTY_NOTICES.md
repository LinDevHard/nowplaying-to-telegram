# Third-Party Notices

This project uses official public APIs and a third-party Telegram MTProto client.

## Spotify Web API

Used to read the authenticated user's currently playing track metadata through the `user-read-currently-playing` scope.

- Docs: https://developer.spotify.com/documentation/web-api
- Policy: https://developer.spotify.com/policy

This project does not download audio from Spotify.

## Apple iTunes Search API

Used to discover 30-second preview URLs for matching tracks.

- Docs: https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/

Downloaded preview files are generated local runtime artifacts and are intentionally excluded from the repository.

## Telegram / Telethon

Telegram profile music is updated through a logged-in user MTProto session. The Bot API is not enough for `account.saveMusic`.

- Telegram API docs: https://core.telegram.org/api
- Telethon: https://github.com/LonamiWebs/Telethon

See Telethon's upstream repository and package metadata for its current license terms.
