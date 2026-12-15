# Quake 3 Discord Bot

Discord bot reporting live status from a Quake3E server running in a docker container, using MQTT for event delivery and Redis for log storage. Because Quake 3 wasn't 2022 enough.

## On-demand Q3 server

The Discord bot, MQTT broker, Redis, and container parser run normally, while the Q3 server stays stopped until someone uses `!newgame`. The command starts Q3 if needed, then follows the existing new-game behavior. Other server commands do not wake it.

Set `idle_shutdown_minutes` in `secrets.ini` to choose the empty-server timeout; it defaults to `10`. The countdown begins when the server is ready with no connected clients or when its last client leaves. A joining client or another `!newgame` resets the countdown.

On a new deployment, build and create the server container without starting it, then start the normal stack:

```sh
docker compose --profile on-demand create --build q3server
docker compose up -d
```

For an existing deployment, stop the running server once after updating the Compose file, then start the normal stack:

```sh
docker update --restart=no q3server
docker compose --profile on-demand stop q3server
docker compose up -d
```

The parser manages the Q3 container through the Docker socket already mounted into that service. It remains running while Q3 is stopped and resumes log forwarding when the server starts.
