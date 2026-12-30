// Installed and kept up to date by the backup sidecar. Edits here are overwritten.
__config() -> {
    'scope' -> 'global',
    'command_permission' -> 'ops',
    'commands' -> {'' -> _() -> task(_() -> request_backup())}
};

global_url = '__API_URL__';

announce(message) -> (
    print(player('all'), format('y ' + message));
    logger('info', message)
);

// http_request blocks, so this runs in a task. It needs the Scarpet Additions mod.
// The sidecar kicks everyone and does the rest.
request_backup() -> (
    status = http_request({'uri' -> global_url, 'method' -> 'POST', 'body' -> ''}):'status_code';
    announce(if (status == null, 'Could not reach the backup sidecar, nothing was restarted',
                 status == 202, 'Backup starting, the server is going down',
                 status == 409, 'A backup is already running',
                 'Backup request failed with status ' + status))
);
