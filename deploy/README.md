# Running on fivepi

Install or update the timers (from `~/claude-trade` on the Pi):

    sudo cp deploy/claude-trade-*.service deploy/claude-trade-*.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now claude-trade-daily.timer claude-trade-execute.timer claude-trade-review.timer

Check them:

    systemctl list-timers 'claude-trade*'
    journalctl -u claude-trade-daily -n 100      # last after-close run
    journalctl -u claude-trade-execute -n 100    # last execution
    journalctl -u claude-trade-review -n 100     # last weekend review
    tail -n 100 logs/agent.log

Stop all new orders at once: `touch ~/claude-trade/STOP` (delete the file to resume).
Pause the schedule: `sudo systemctl disable --now claude-trade-daily.timer claude-trade-execute.timer`.
