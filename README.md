[![Docker Pulls](https://img.shields.io/docker/pulls/itzg/mc-backup.svg)](https://hub.docker.com/r/itzg/mc-backup)
[![Build](https://github.com/itzg/docker-mc-backup/actions/workflows/build.yml/badge.svg)](https://github.com/itzg/docker-mc-backup/actions/workflows/build.yml)
[![Discord](https://img.shields.io/discord/660567679458869252?label=Discord&logo=discord)](https://discord.gg/DXfKpjB)

A side-car container that takes safe offline backups of an [itzg/minecraft-server](https://github.com/itzg/docker-minecraft-server) server. It follows the server container through its whole lifecycle: it waits for a good moment, stops the server, checks that it really exited cleanly, copies the data, starts it again, and archives the copy while people play.

This is a fork of [itzg/docker-mc-backup](https://github.com/itzg/docker-mc-backup). The original live backups are still here and are still the default. Set `BACKUP_MODE=offline` for the behaviour described below.

**This does NOT support Bedrock edition. Use [a community provided solution](https://github.com/itzg/docker-minecraft-bedrock-server#community-solutions) for that.**

## Why offline backups

A live backup copies a world while the server is still running. It depends on `save-off` and `save-all flush` to hold the files still, and mods can keep writing anyway. When that goes wrong, `tar` reports `file changed as we read it` and you may not find out the backup is bad until you need it. A stopped server has nothing left to write, so offline is the better idea in general.

The flush itself is what makes it necessary for some servers. `save-all flush` makes the server thread wait until everything is saved, and on some worlds the server never comes back from it.

- [MC-106551](https://mojira.dev/MC-106551) reports crashes when using `/save-all flush`, including a watchdog crash. Mojang resolved it as Fixed in 2020, but I don't believe that is the case.
- It still looks like an issue to me. On a modded Fabric 1.20.4 server, `save-all flush` got the server killed by the watchdog while it waited in `ThreadedAnvilChunkStorage.save`. Plain `save-all` worked. I have not proven that this is the same underlying fault, only that the same command still takes a server down.
- People are still building mods that take saving off the server thread. [Shinoyuki-BetterAutoSave](https://modrinth.com/mod/shinoyuki-betterautosave) (Forge and NeoForge) does this, and [makes a live `/save-all flush` return without blocking](https://modrinth.com/mod/shinoyuki-betterautosave/version/sKvV0Oa2). [Fast Async World Save](https://www.curseforge.com/minecraft/mc-mods/fast-async-world-save-forge-fabric) also moves saving off the main thread.

Mods like these could have helped me, but I did not find one I could use on Fabric 1.20.4. I think offline backups are the better idea anyway, whether or not you ever hit this bug, and they do not depend on a mod existing for your version. Offline mode never sends `save-all flush`.

## Offline mode

When a backup is due and allowed to run:

1. Send a plain `save-all`.
2. Check again that the server is healthy and that stopping it is still allowed.
3. Run `docker stop` with no kill timeout, then inspect the container. It must have exited with code 0, without being OOM killed.
4. Copy the whole data directory to `OFFLINE_WORK_DIR`.
5. Start the server again.
6. Archive, upload and prune using the configured `BACKUP_METHOD`, working only from the copy.

The server is only down for the stop, the copy and the boot. If the copy fails after a clean exit, the server is still started. If archiving or uploading fails, the copy is kept in `OFFLINE_WORK_DIR` as `failed-<timestamp>`, and you need to remove it yourself.

If the backup container itself is restarted partway through, it starts a server that it had stopped cleanly. After an unclean stop it leaves it down. A half-made copy is thrown away, and a finished copy that was still waiting is archived.

Archives are created as the user that owns `/backups`, the same as live backups.

### After an unclean exit

If the exit was not clean, or cannot be verified, nothing is copied and **the server is left stopped**. Booting a possibly damaged world unattended could make it worse. Backups stay on hold, even if the backup container restarts.

Once you have looked at it and started the server yourself, the hold clears when Docker reports the new boot as `healthy`. Backups then carry on as normal.

### When backups run

`CRON_SCHEDULE` or `BACKUP_INTERVAL` decides when a backup is due. The other settings decide whether it may run:

- **Outside the kick window**, the server must have been empty for `OFFLINE_IDLE_TIME`. Otherwise that run is skipped, not queued.
- **Inside the kick window**, the backup runs even if players are online, and they are disconnected. The window does not trigger a backup, so schedule one inside it. Without a window, players are never kicked.
- `MIN_BACKUP_SEPARATION` applies to every scheduled backup. A run outside the window is also skipped if it would land too close to the next one inside it, so the nightly backup is not blocked by an earlier one.

The server is only ever being stopped for one backup at a time, and copies are archived one at a time. A slow upload does not hold back the next backup. If two copies are already waiting to be archived, that run is skipped.

### Offline settings

- `BACKUP_MODE`=live : Set to `offline` to enable this mode
- `MC_CONTAINER` : Required. The Minecraft server's service name in the compose file, or its `container_name`. The service name only works if this container is in the same compose project. It is also the default for `RCON_HOST`
- `OFFLINE_WORK_DIR` : Required. An existing directory with room for two full, uncompressed copies of the server, one being archived and one waiting. It also holds the lifecycle state, so keep it on a persistent volume, separate from `/data` and `/backups`
- `OFFLINE_IDLE_TIME`=15m
- `KICK_WINDOW_START`, `KICK_WINDOW_END` : `HH:MM` in `TZ`. May span midnight. Set both or neither
- `MIN_BACKUP_SEPARATION`=0
- `PLAYERS_ONLINE_CHECK_INTERVAL`=15s : How often to check health and player count

These upstream settings keep their meaning in offline mode:

- `PAUSE_IF_NO_PLAYERS`=false : Skip a scheduled backup if nobody has played since the last one. This works with `CRON_SCHEDULE` too. It is read from the player files, so a short visit is not missed. `backup now` ignores it
- `INITIAL_DELAY`=2m, `BACKUP_ON_STARTUP`=true : Only with `BACKUP_INTERVAL`, as for live backups
- `PRE_SAVE_ALL_SCRIPT` : Runs just before the server is saved and stopped, so it can warn players. A failure is logged and the backup carries on
- `ENABLE_SAVE_ALL`=true : Set to `false` to leave saving to the server shutdown
- `PRE_BACKUP_SCRIPT`, `POST_BACKUP_SCRIPT` : Run around the archiving step, which does not keep the server down

`ENABLE_SYNC`, `SKIP_LOCKING`, `PRE_SAVE_ON_SCRIPT` and `CRON_BACKUP_UID` do not apply: the copy is made from a stopped server, only one backup may run, saving is never turned off, and archives already take the owner of `/backups`. `backup now` behaves like a run inside the kick window, even if none is configured: it ignores `OFFLINE_IDLE_TIME` and **disconnects anyone online**. It also ignores `MIN_BACKUP_SEPARATION`. The health checks and the one-backup-at-a-time rule still apply.

### Kick messages

Before stopping the server the sidecar kicks everyone over RCON, so they know why they left:

- `Server restarting for an offline backup` : a scheduled run in the kick window
- `Server restarting for a manual backup` : `backup now`
- `Server restarting for a manual in-game backup` : `/restart-and-backup`

A scheduled run outside the kick window only happens on an empty server, so it kicks nobody.

### In-game command

Set `IN_GAME_COMMAND=true` and operators get `/restart-and-backup`. It runs `backup now`, and nobody is kicked if the sidecar cannot take the backup.

The server needs [Fabric Carpet](https://modrinth.com/mod/carpet) and [Scarpet Additions](https://modrinth.com/mod/scarpet-additions). The sidecar writes the script into the world's `scripts` folder through the Docker socket and loads it after every server boot.

- `API_PORT`=8931 : Port of the API the command calls
- `API_BIND`=127.0.0.1 : Address it listens on. There is **no authentication**, so only widen this on a network where everything is trusted
- `API_URL`=http://127.0.0.1:8931 : How the server reaches the sidecar. With host networking the defaults work. On a shared Docker network, set `API_BIND=0.0.0.0` and `API_URL=http://mc-backup:8931`

Turning the setting off again leaves the script in the world. Remove it with `/script unload restart-and-backup` and delete the file.

### Offline example

```yaml
services:
  mc:
    image: itzg/minecraft-server
    container_name: mc
    restart: unless-stopped
    environment:
      EULA: "TRUE"
      STOP_DURATION: "600"
    volumes:
      - /path/to/mc-data:/data
  backups:
    build: https://github.com/BenjiThatFoxGuy/docker-mc-backup.git
    restart: unless-stopped
    environment:
      BACKUP_MODE: offline
      MC_CONTAINER: mc
      OFFLINE_WORK_DIR: /work
      TZ: Europe/Warsaw
      CRON_SCHEDULE: "0 4,12,18 * * *"
      KICK_WINDOW_START: "03:00"
      KICK_WINDOW_END: "07:00"
      MIN_BACKUP_SEPARATION: 3h
    volumes:
      - /path/to/mc-data:/data:ro
      - /path/to/mc-backups:/backups
      - /path/to/mc-backup-work:/work
      - /var/run/docker.sock:/var/run/docker.sock
```

The Minecraft container needs a Docker health check, which `itzg/minecraft-server` already has. It cannot use `--rm`.

`itzg/minecraft-server` kills the server if it has not stopped within `STOP_DURATION`, which is 60 seconds by default. That counts as an unclean exit and leaves the server down, so set it well above your longest shutdown save.

## Environment variables

### Common variables

- `SRC_DIR`=/data
- `BACKUP_NAME`=world
- `NAME_WITH_VERSION` : Set to "true" to append the server version to the backup name.
- `BACKUP_METHOD`=tar  : [see below](#backup-methods)
- `INITIAL_DELAY`=2m
- `BACKUP_INTERVAL`=24h
- `BACKUP_ON_STARTUP`=true : Set to false to skip first backup on startup.
- `PAUSE_IF_NO_PLAYERS`=false
- `PLAYERS_ONLINE_CHECK_INTERVAL`=5m
- `CRON_SCHEDULE`: disabled unless set, [see below](#cron-scheduling) how to enable
- `CRON_BACKUP_UID`: Can be set to user id to run cron schedule as non-root.
- `PRUNE_BACKUPS_DAYS`=7
- `PRUNE_BACKUPS_COUNT`= -disabled unless set (only works with tar/rsync)
- `PRUNE_RESTIC_RETENTION`=--keep-within `PRUNE_BACKUPS_DAYS`d
- `RCON_HOST`=localhost
- `RCON_PORT`=25575
- `RCON_PASSWORD`=minecraft
- `RCON_PASSWORD_FILE`: Can be set to read the RCON password from a file. Overrides `RCON_PASSWORD` if both are set.
- `RCON_RETRIES`=5 : Set to a negative value to retry indefinitely
- `RCON_RETRY_INTERVAL`=10s
- `SERVER_HOST`=`RCON_HOST` : Can be set if the game and RCON are accessible on different addresses.
- `SERVER_PORT`=25565
- `INCLUDES`=. : comma separated list of include patterns relative to directory specified by `SRC_DIR` where `.` specifies all of that directory should be included in the backup.
- `ENABLE_SAVE_ALL`=true : Set to `false` to skip the `save-all` Minecraft server command before backup. This is useful if you experience issues with the server hanging on `save-all` command, **AND** it is ensured that the server regularly saves the world data to disk (i.e., autosave is enabled).
- `ENABLE_SYNC`=true : Set to `false` to skip the `sync` Linux command that flushes the file system buffers to disk after the `save-all` Minecraft server command. Only disable this if you are experiencing issues (e.g., in cluster environments) and know what you are doing (see [issue #189](https://github.com/itzg/docker-mc-backup/issues/189)).
- `EXCLUDES`=\*.jar,cache,logs,\*.tmp : commas separated list of file patterns to exclude from the backup. To disable exclusions, set to an empty string.
- `EXCLUDES_FILE`: Can be set to read the list of excludes (one per line) from a file. Can be used with `EXCLUDES` to add more excludes.
- `TZ` : Can be set to the timezone to use for logging
- `PRE_SAVE_ALL_SCRIPT`, `PRE_BACKUP_SCRIPT`, `PRE_SAVE_ON_SCRIPT`, `POST_BACKUP_SCRIPT`, `*_SCRIPT_FILE`: See [Backup scripts](#backup-scripts)
- `SKIP_LOCKING` (true for restic, false for others): skips locking the `$DEST_DIR`, which prevents concurrent backup operations, such as scheduled and "now" executions

If `PRUNE_BACKUPS_DAYS` is set to a positive number, it'll delete old `.tgz` backup files from `DEST_DIR`. By default deletes backups older than a week.

If `BACKUP_INTERVAL` is set to 0 or smaller, script will run once and exit.

Both `INITIAL_DELAY` and `BACKUP_INTERVAL` accept times in `sleep` format: `NUMBER[SUFFIX] NUMBER[SUFFIX] ...`.
SUFFIX may be 's' for seconds (the default), 'm' for minutes, 'h' for hours or 'd' for days.

Examples:
- `BACKUP_INTERVAL`="1.5d" -> backup every one and a half days (36 hours)
- `BACKUP_INTERVAL`="2h 30m" -> backup every two and a half hours
- `INITIAL_DELAY`="120" -> wait 2 minutes before starting

The `PAUSE_IF_NO_PLAYERS` option lets you pause backups if no players are online.

If `PAUSE_IF_NO_PLAYERS`="true" and there are no players online after a backup is made, then instead of immediately scheduling the next backup, the script will start checking the server's player count every `PLAYERS_ONLINE_CHECK_INTERVAL` (defaults to 5 minutes). Once a player joins the server, the next backup will be scheduled in `BACKUP_INTERVAL`.

`EXCLUDES` is a comma-separated list of glob(3) patterns to exclude from backups. By default excludes all jar files (plugins, server files), logs folder and cache (used by i.e. PaperMC server).

### Cron scheduling

> [!WARNING]
> The container must be run with root user to launch `crond`. While you can use `CRON_BACKUP_UID` parameter to use non-root user, this is still less secure than running the container as non-root user.

Enable clock based scheduling with Cron by setting `CRON_SCHEDULE` to a value in the format of a [cron expression](https://en.wikipedia.org/wiki/Cron#Cron_expression).

#### Examples
- `CRON_SCHEDULE`="0 4 * * *" -> backup every day at 4 am
- `CRON_SCHEDULE`="0 * * * *" -> backup every hour
- `CRON_SCHEDULE`="0 0 1 * *" -> backup at the 1st day of every month

The time is in UTC timezone by default, but if you want to use your servers local time, you can pass it to the container as seen in the `volumes` section below:

```yaml
backup:
  image: itzg/mc-backup
  restart: unless-stopped
  environment:
    CRON_SCHEDULE: "0 4 * * *"
    CRON_BACKUP_UID: "1000"
  volumes:
    /etc/localtime:/etc/localtime:ro
    /etc/timezone:/etc/timezone:ro
```

To run the backups as a non-root user, set `CRON_BACKUP_UID` to a user id and the backup processes will be spawned with that user. Service attribute `user` is incompatible with cron scheduling.

> [!NOTE]
> Setting `CRON_SCHEDULE` overrides other interval based backup triggering and thus these parameters have no effect while it's set: `INITIAL_DELAY`, `BACKUP INTERVAL`, `BACKUP_ON_STARTUP`, `PAUSE_IF_NO_PLAYERS` and `PLAYERS_ONLINE_CHECK_INTERVAL`

### Backup methods

Set `BACKUP_METHOD` to one of the following, where the default is `tar`.

#### `tar`

- `DEST_DIR`=/backups
- `LINK_LATEST`=false
- `TAR_COMPRESS_METHOD`=gzip
- `TAR_COMPRESS_PARAMETERS`

`LINK_LATEST` is a true/false flag that creates a symbolic link to the latest backup.

`TAR_COMPRESS_METHOD` is the compression method used by tar. Valid value: bzip2 gzip lzip lzma lzop xz zstd

`TAR_COMPRESS_PARAMETERS` sets the parameters for compression. Leaving this blank is fine.

#### `rsync`

- `DEST_DIR`=/backups
- `LINK_LATEST`=false

`LINK_LATEST` is a true/false flag that creates a symbolic link to the latest backup.

#### `restic`

- `RESTIC_ADDITIONAL_TAGS`=mc_backups : additional tags to apply to the backup. Set to an empty string to disable additional tags.
- `RESTIC_VERBOSE`=false : set to "true" to enable verbose output during restic backup operation

See [restic documentation](https://restic.readthedocs.io/en/latest/030_preparing_a_new_repo.html) on what variables are needed to be defined.
At least one of the `RESTIC_PASSWORD*` variables need to be defined, along with one of the `RESTIC_REPOSITORY*` variables.

Use the `RESTIC_ADDITIONAL_TAGS` variable to define a space separated list of additional restic tags. The backup will always be tagged with the value of `BACKUP_NAME`. e.g.: `RESTIC_ADDITIONAL_TAGS=mc_backups foo bar` will tag your backup with `foo`, `bar`, `mc_backups` and the value of `BACKUP_NAME`.

By default, the hostname, typically the container/pod's name, will be used as the Restic backup's hostname. That can be overridden by setting `RESTIC_HOST`. The legacy `RESTIC_HOSTNAME` variable is also supported when `RESTIC_HOST` is not set.

If you want to limit the restic backup upload speed, you can set the `RESTIC_LIMIT_UPLOAD` variable to a value in KiB/s. For example, `RESTIC_LIMIT_UPLOAD=1024` will limit the upload speed to approximately 1 MiB/s. By default, there is no limit.

If multiple containers share the same repository, use `RESTIC_RETRY_LOCK` (e.g., 5m) to define how long Restic should retry acquiring the repository lock before giving up. This helps avoid conflicts during overlapping backup runs by allowing time for other jobs to finish and release the lock.

You can fine tune the retention cycle of the restic backups using the `PRUNE_RESTIC_RETENTION` variable. Take a look at the [restic documentation](https://restic.readthedocs.io/en/latest/060_forget.html) for details.

> **_EXAMPLE_**  
> Setting `PRUNE_RESTIC_RETENTION` to `--keep-daily 7 --keep-weekly 5 --keep-monthly 12 --keep-yearly 75` will keep the most recent 7 daily snapshots, then 4 (remember, 7 dailies already include a week!) last-day-of-the-weeks and 11 or 12 last-day-of-the-months (11 or 12 depends if the 5 weeklies cross a month). And finally 75 last-day-of-the-year snapshots. All other snapshots are removed.

| :warning: | When using restic as your backup method, make sure that you fix your container hostname to a constant value! Otherwise, each time a container restarts it'll use a different, random hostname which will cause it not to rotate your backups created by previous instances! |
|-----------|---|

| :warning: | When using restic, at least one of `HOSTNAME` or `BACKUP_NAME` must be unique, when sharing a repository. Otherwise other instances using the same repository might prune your backups prematurely. |
|-----------|---|

| :warning: | SFTP restic backend is not directly supported. Please use RCLONE backend with SFTP support. |
|-----------|---|

- Information about required S3 permissions [can be found here](https://restic.readthedocs.io/en/latest/080_examples.html)

#### `rclone`
Rclone acts as the `tar` backup method but automatically moves the compressed files to a remote drive via [rclone](https://rclone.org/).

There are a few special environment variables for the rclone method.

- `RCLONE_REMOTE` is the name of the remote you've configured in your rclone.conf, see [remote setup](https://rclone.org/remote_setup/).
- `RCLONE_COMPRESS_METHOD`=gzip
- `DEST_DIR`=/backups is the container path where the archive is temporarily created
- `RCLONE_DEST_DIR` is the directory on the remote

Other parameters such as `PRUNE_BACKUPS_DAYS`, `TAR_COMPRESS_PARAMETERS`, and `BACKUP_NAME` are all used as well.

**Note** that you will need to place your rclone config file in `/config/rclone/rclone.conf`.
This can be done by adding it through docker-compose,

```yaml
- ./rclone.config:/config/rclone/rclone.conf:ro
```
or by running the config wizard in a container and mounting the volume.
```shell
docker run -it --rm -v rclone-config:/config/rclone rclone/rclone config
```

then you must bind the volume **for the mc-backup process**
```yaml
volumes:
  - rclone-config:/config/rclone
```
**and the service**
```yaml
volumes:
  rclone-config:
    external: true
```

## Volumes

- `/data` :
  Should be attached read-only to the same volume as the `/data` of the `itzg/minecraft-server` container
- `/backups` :
  The volume where incremental tgz files will be created, if using tar backup method.

## Restoring tar backups

This image includes a script called `restore-backup` which will:
1. Check if the `$SRC_DIR` (default is `/data`) is empty
2. and if any files are available in `$DEST_DIR` (default is `/backups`), 
3. then un-tars the newest one into `$SRC_DIR`

The [compose file example](#docker-compose) shows creating an "init container" to run the restore

## Restoring rsync backups

This image includes a script called `restore-rsync-backup` which will:
1. Check if the `$SRC_DIR` (default is `/data`) is empty
2. and if any folders are available in `$DEST_DIR` (default is `/backups`), 
3. then rsyncs back the newest one into `$SRC_DIR`

The [compose file example](#docker-compose) shows creating an "init container" to run the restore

## On-demand backups

If you would like to kick off a backup prior to the next backup interval, you can `exec` the command `backup now` within the running backup container. For example, using the [Docker Compose example](examples/docker-compose.yml) where the service name is `backups`, the exec command becomes:

```shell
docker-compose exec backups backup now
```

This mechanism can also be used to avoid a long running container completely by running a temporary container, such as:

```shell
docker run --rm ...data and backup -v args... itzg/mc-backup backup now
```

## Backup scripts

The `PRE_SAVE_ALL_SCRIPT`, `PRE_BACKUP_SCRIPT`, `PRE_SAVE_ON_SCRIPT`, and `POST_BACKUP_SCRIPT`, variables may be set to a bash script to run before and after the backup process.
Potential use-cases include sending notifications, or replicating a restic repository to a remote store.

The backup waits for the server to respond to a rcon "save-on" command before running the scripts. After, the `PRE_SAVE_ALL_SCRIPT` is run, followed by rcon "save-off" and "save-all" commands. Then, the `PRE_BACKUP_SCRIPT` is run, followed by the backup process. Then, the `PRE_SAVE_ON_SCRIPT` is run, followed by a rcon "save-on" command. Finally, the `POST_BACKUP_SCRIPT` is run.

`PRE_SAVE_ON_SCRIPT` and `POST_BACKUP_SCRIPT` are both passed the exit code of the backup as the first argument, and the path to a log of the backup tool's output as the second argument. This may be used to take different actions depending on whether or not the backup failed.

Alternatively `PRE_SAVE_ALL_SCRIPT_FILE` `PRE_BACKUP_SCRIPT_FILE`, `PRE_SAVE_ON_SCRIPT_FILE`, and `POST_BACKUP_SCRIPT_FILE` may be set to the path of a script that has been mounted into the container. The file must be executable.

Note that `*_FILE` variables will be overridden by their non-FILE versions if both are set.

Some notes:

- When specifying the script directly in Docker compose files any `$` that are being used to refer to environment variables must be doubled up (i.e. `$$`) else Compose will try to substitute them

### Example

With an executable file called `post-backup.sh` next to the compose file with the following contents

```sh
echo "Backup from $RCON_HOST to $DEST_DIR finished"
```

and the following compose definition

```yaml
version: '3.7'

services:
  mc:
    image: itzg/minecraft-server
    ports:
      - "25565:25565"
    environment:
      EULA: "TRUE"
      TYPE: PAPER
    volumes:
      - mc:/data
  backups:
    image: itzg/mc-backup
    environment:
      BACKUP_INTERVAL: "2h"
      RCON_HOST: mc
      PRE_BACKUP_SCRIPT: |
        echo "Before backup!"
        echo "Also before backup from $$RCON_HOST to $$DEST_DIR"
      POST_BACKUP_SCRIPT_FILE: /post-backup.sh
    volumes:
      # mount the same volume used by server, but read-only
      - mc:/data:ro
      # use a host attached directory so that it in turn can be backed up
      # to external/cloud storage
      - ./mc-backups:/backups
      - ./post-backup.sh:/post-backup.sh:ro

volumes:
  mc: {}

```

## Example

### Kubernetes

An example StatefulSet deployment is provided [in this repository](test-deploy.yaml).

The important part is the containers definition of the deployment:

```yaml
containers:
  - name: mc
    image: itzg/minecraft-server
    env:
      - name: EULA
        value: "TRUE"
    volumeMounts:
      - mountPath: /data
        name: data
  - name: backup
    image: mc-backup
    imagePullPolicy: Never
    securityContext:
      runAsUser: 1000
    env:
      - name: BACKUP_INTERVAL
        value: "2h 30m"
    volumeMounts:
      - mountPath: /data
        name: data
        readOnly: true
      - mountPath: /backups
        name: backups
```

### Docker Compose

```yaml
version: "3.8"

services:
  mc:
    image: itzg/minecraft-server:latest
    ports:
      - "25565:25565"
    environment:
      EULA: "TRUE"
      TYPE: PAPER
    depends_on:
      restore-backup:
        condition: service_completed_successfully
    volumes:
      - ./mc-data:/data
  # "init" container for mc to restore the data volume when empty    
  restore-backup:
    # Same image as mc, but any base image with bash and tar will work
    image: itzg/mc-backup
    restart: "no"
    entrypoint: restore-tar-backup
    volumes:
      # Must be same mount as mc service, needs to be writable
      - ./mc-data:/data
      # Must be same mount as backups service, but can be read-only
      - ./mc-backups:/backups:ro
  backups:
    image: itzg/mc-backup
    depends_on:
      mc:
        condition: service_healthy
    environment:
      BACKUP_INTERVAL: "2h"
      RCON_HOST: mc
      # since this service waits for mc to be healthy, no initial delay is needed
      INITIAL_DELAY: 0
    volumes:
      - ./mc-data:/data:ro
      - ./mc-backups:/backups
```

### Restic with rclone

Setup the rclone configuration for the desired remote location
```shell
docker run -it --rm -v rclone-config:/config/rclone rclone/rclone config
```

Setup the `itzg/mc-backup` container with the following specifics
- Set `BACKUP_METHOD` to `restic`
- Set `RESTIC_PASSWORD` to a restic backup repository password to use
- Use `rclone:` as the prefix on the `RESTIC_REPOSITORY`
- Append the rclone config name, colon (`:`), and specific sub-path for the config type

In the following example `CFG_NAME` and `BUCKET_NAME` need to be changed to specifics for the rclone configuration you created:
```yaml
version: "3"

services:
  mc:
    image: itzg/minecraft-server
    environment:
      EULA: "TRUE"
    ports:
      - 25565:25565
    volumes:
      - mc:/data
  backup:
    image: itzg/mc-backup
    environment:
      RCON_HOST: mc
      BACKUP_METHOD: restic
      RESTIC_PASSWORD: password
      RESTIC_REPOSITORY: rclone:CFG_NAME:BUCKET_NAME
    volumes:
      # mount volume pre-configured using a host mounted file
      - ./rclone.conf:/config/rclone/rclone.conf
      # or configure one into a named volume using
      # docker run -it --rm -v rclone-config:/config/rclone rclone/rclone config
      # and change the above to
      # - rclone-config:/config/rclone
      - mc:/data:ro
      - backups:/backups

volumes:
# Uncomment this if using the config step above
#  rclone-config:
#    external: true
  mc: {}
  backups: {}
```
