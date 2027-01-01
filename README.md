# Curated IPTV Playlist & EPG

Automatically builds and publishes a curated, free-to-air IPTV M3U playlist paired with a pruned XMLTV Electronic Program Guide every 6 hours via GitHub Actions + GitHub Pages.

## Live URLs

Paste these directly into TiviMate, Jellyfin, Kodi, Channels DVR, or VLC:

- **Playlist (M3U)**: `https://dustincassiday.github.io/iptv-curator/playlist.m3u`
- **Guide (XMLTV Gzipped)**: `https://dustincassiday.github.io/iptv-curator/guide.xml.gz`
- **Status & Report**: `https://dustincassiday.github.io/iptv-curator/`

## What's Included

- **Regions**: United States (`US`), United Kingdom (`UK`), and Albania / Kosovo (`AL`, including Albanian-language feeds)
- **Categories**:
  - News & Documentaries
  - Movies & Entertainment
  - Sports
  - Music
  - Kids & Family
  - Culture & Lifestyle
  - Travel & Outdoor
- **EPG-only by default**: Channels without TV guide data are excluded (`"only_with_epg": true`).
- **Live stream validation**: GitHub Actions probes stream URLs (`--check-streams`) on every run and drops offline links.
- **Sources**:
  - Channels & streams: [iptv-org API](https://iptv-org.github.io/api/)
  - EPG guide data: [epgshare01](https://epgshare01.online/) (`US2`, `UK1`, `AL1`)

## Customizing (No Local Setup Needed)

Edit `config.json` directly on GitHub and commit to `main` — the workflow automatically rebuilds and republishes within ~1 minute:

- **`only_with_epg`**: Keep `true` to only include channels with guide listings, or set to `false` to include all channels.
- **`max_channels_per_group`**: Cap channels per `Country | Category` group (`0` for unlimited).
- **`include_channel_ids` / `exclude_channel_ids`**: Pin or hide specific `iptv-org` channel IDs.
- **`epg_overrides`**: Manually map any `iptv-org` channel ID to an XMLTV channel ID.
- **`custom_channels`**: Append your own stream URLs alongside the curated list.
