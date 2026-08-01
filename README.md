# Henry House Home Assistant Apps

This repository publishes the Home Assistant Discord Support Agent as a
repository-backed Home Assistant app.

The app source contains no household secrets. Configure the Discord token,
guild, channels, and allowed user IDs only through the Home Assistant app
configuration UI.

## Install

1. In Home Assistant, open **Settings > Apps > App Store**.
2. Open the repository menu.
3. Add this repository URL:

   ```text
   https://github.com/noelmage/ha-discord-support-agent-repository
   ```

4. Install **Home Assistant Discord Support Agent** from the repository-backed
   source.
5. Verify the app configuration, backups, watchdog, and update entity before
   removing any sideloaded/local copy.

## Operational Notes

- The repository-backed app is the canonical install path.
- The local/sideloaded app should be treated as transitional only.
- Do not commit `/data`, app options, Discord tokens, channel IDs, or audit
  databases.
