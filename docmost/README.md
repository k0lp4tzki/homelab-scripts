# Docmost

Helpers for a self-hosted [Docmost](https://docmost.com) in Docker. They work directly on the database, so make a backup first and check them after a Docmost update.

The defaults `docmost`, `docmost` and `docmost-db-1` can be changed with `DB_USER`, `DB_NAME` and `DB_CONTAINER`.

## delete-user.sh

Deletes a user by email address, **without asking again**. Pages, spaces and groups stay; the reference to the user is removed from them.

```bash
./delete-user.sh user@example.com
```

Thanks to `mahmoud-samy` for the `page_history` constraint.

## list-invites.sh

Prints the links of all open invitations, for example if no mail server is configured.

```bash
DB_PASSWORD="..." DOMAIN="https://docs.example.com" ./list-invites.sh
```
