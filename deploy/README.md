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

Backups: every night at 23:45 Berlin time to `/mnt/schoolos/claude-trade/backups` (USB stick, newest 14).
Make one now with `.venv/bin/python -m agent backup`. To restore one, stop the timers first, then:

    cp data/agent.db data/agent-damaged.db
    rm -f data/agent.db-wal data/agent.db-shm
    gunzip -c /mnt/schoolos/claude-trade/backups/agent-YYYY-MM-DD.db.gz > data/agent.db
    .venv/bin/python -m agent check

`.env` (keys and tokens) is not in the backup.

Stop all new orders at once: `touch ~/claude-trade/STOP` (delete the file to resume).
Pause the schedule: `sudo systemctl disable --now claude-trade-daily.timer claude-trade-execute.timer`.
