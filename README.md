# CoH3 Brasil Monitor

Monitor automático das partidas dos jogadores brasileiros de **Company of Heroes 3**. Ele roda no GitHub Actions a cada 15 minutos e publica cards das partidas em um canal privado do Discord.

## Configuração

1. Em **Settings → Secrets and variables → Actions**, crie o secret `DISCORD_WEBHOOK_URL` com a URL do webhook do Discord.
2. Para rodar na hora, vá em **Actions → CoH3 Brasil Monitor (Hardened) → Run workflow**.
