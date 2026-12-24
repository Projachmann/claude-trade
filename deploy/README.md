# Running on fivepi

Install or update the timers (from `~/claude-trade` on the Pi):

    sudo cp deploy/claude-trade-*.service deploy/claude-trade-*.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now claude-trade-daily.timer claude-trade-execute.timer claude-trade-review.timer claude-trade-backup.timer

Check them:

    systemctl list-timers 'claude-trade*'
    journalctl -u claude-trade-daily -n 100      # last after-close run
    journalctl -u claude-trade-execute -n 100    # last execution
    journalctl -u claude-trade-review -n 100     # last weekend review
    tail -n 100 logs/agent.log

Backups: every night at 23:45 Berlin time to `/mnt/usb/claude-trade/backups` (USB stick, newest 14) and to Google Drive,
folder `ClaudeTrade/backups` (30 days), using the rclone login `gdrive` that SchoolOS set up.
Make one now with `.venv/bin/python -m agent backup`. To restore one, stop the timers first, then:

    cp data/agent.db data/agent-damaged.db
    rm -f data/agent.db-wal data/agent.db-shm
    gunzip -c /mnt/usb/claude-trade/backups/agent-YYYY-MM-DD.db.gz > data/agent.db
    .venv/bin/python -m agent check

`.env` (keys and tokens) is not in the backup.

Alerts: every evening run (Mon-Fri) ends with a short summary, even when nothing happened (`agent/notify.py`).
When a job fails, `claude-trade-alert@.service` sends a phone notification (`failure_alert.py`).
Test it with `sudo systemctl start claude-trade-alert@test.service`. If the Pi itself is off, nothing is sent.

USB stick: label `usb-storage`, opened at `/mnt/usb` for all projects, one folder per project. The same stick is
also available at `/mnt/schoolos`, which SchoolOS uses. Both lines are in `/etc/fstab`.

Stop all new orders at once: `touch ~/claude-trade/STOP` (delete the file to resume).
Pause the schedule: `sudo systemctl disable --now claude-trade-daily.timer claude-trade-execute.timer`.
