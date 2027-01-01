# Reservas

Appointment booking for a small business with one or more rooms: customers book
online, the manager runs everything from the admin site. English, Spanish and
German. No JavaScript on the customer pages.

Django 6.0 (django-prometheus does not support 6.1 yet), PostgreSQL, Unfold admin.

## Development

Needs [mise](https://mise.jdx.dev) and Docker (for the database).

    mise trust && mise install
    mise run setup      # .env, dependencies, database, tables

Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env` (see
[Google client](#google-client)), then:

    mise run run        # http://localhost:8000
    mise run worker     # second terminal: emails and calendar

Open the site and sign in: **the first person to sign in becomes the administrator**
and goes straight to the admin. Everybody after that is a customer.

Emails are printed by the worker until `EMAIL_HOST` is set. The admin warns about
this under Sent messages. For Gmail use `smtp.gmail.com`, port 587, your address as
user and sender, and an app password (myaccount.google.com/apppasswords). `mise tasks` lists
the rest.

## Production

`mise run env` creates `.env` with a random `SECRET_KEY`. In it set `DEBUG=false`,
`SITE_URL` (https), `DB_PASSWORD`, the `GOOGLE_*` and `EMAIL_*` values and
`TIME_ZONE`. Choose `DB_PASSWORD` before the first start:
the database keeps the one it was created with.

    mise run docker:up       # database, web and worker

This uses the published image, for amd64 and arm64. A server only needs
`compose.yaml` and `.env`; without mise, run `docker compose --profile app up -d`.

- Update: make a backup, then `mise run docker:update`.
- Stay on one version: set `RESERVAS_VERSION` in `.env`, for example `v0.1.0`.
- Run your own changes: build them first with
  `docker build -t ghcr.io/jadolg/reservas .`

Sign in right away, before you share the address: the first person to do so becomes
the administrator. To decide it beforehand, run `mise run docker:admin`; that
account has a password and can also use Google with the same address.

The site listens on `127.0.0.1:8000`. Put one reverse proxy with https in front
that sets `Host`, `X-Forwarded-Proto` and `X-Forwarded-For`; Caddy does so with
`reverse_proxy localhost:8000`.

Backup: `docker compose exec db pg_dump -U reservas reservas > backup.sql`
The logo is in the `media` volume; keep the original file.

## First steps in the admin

Open `/admin/`. The overview lists what is missing: business details, rooms,
services, working hours.

- **Business**: what customers see, the languages (English, Spanish and German; turn
  off those that you do not need), the booking rules and who of the staff gets the
  emails about new bookings. They are written in the language of that person.
  Customers can have 3 upcoming appointments at a time; change it here for all or on
  the page of one customer.
- **General hours**: for every room without hours of its own, which are on the page
  of the room. One entry can cover several days; add two for a lunch break.
- **Special days**: holidays (no times) or different hours on certain dates, once or
  every year. Past ones are hidden; use the filter to see them.
- **Services**: name, price (in another currency if needed), duration, the
  rooms where it is possible, and whether you approve each booking.
- **Requests reserve the time** (Business, and optionally per service): whether a
  booking that waits for approval takes its time and is in the calendar right away,
  or only once you confirm it. When several customers asked for the same time and
  another room is free, confirming uses that room.

## Booking for customers

**New appointment** in the overview, or a free time in its timeline, offers the free
times of a service like the site does, without the notice and booking window that
customers have. Choose an existing customer or add one with a name and an email
address. For another time, room, duration or price there is a link at the bottom.

## Changes that affect existing appointments

Disabling or removing a service or room, taking a room away from a service, and
changing special days or working hours affects the upcoming appointments that are no
longer possible. The admin lists them first and saves nothing until you agree. Each
one can move to another free room at the same time, if there is one, or be cancelled;
the customers get an email. Removed services and rooms stay in the history.

## Signing in

Customers sign in with Google only, so **the site cannot take bookings until the
Google client below is set up**. The account is created on the first visit.

Staff sign in with Google and go to the admin. They can look at the site as customers see
it (**View site**), but not book there. A password is optional: they set it in
the account menu of the admin, and the login form at `/admin/` only appears once
somebody has one. Administrators add them under **Staff**; others only manage appointments and
customers unless they get more permissions there. For a forgotten password
run `uv run manage.py changepassword <email>`. Customers added by hand in the admin
(phone bookings) need no password: when they sign in with the same address later,
they get that account.

To add a provider, for example Facebook: add
`allauth.socialaccount.providers.facebook` to `INSTALLED_APPS` and its keys to
`SOCIALACCOUNT_PROVIDERS`; the button appears by itself. For an icon, add a
`.facebook::before` rule next to `.google::before` in `style.css`. Only turn on
`EMAIL_AUTHENTICATION` for providers that verify email addresses; otherwise anyone
could take over an account by using its address there.

## Google client

Sign-in and calendar use one OAuth client:

1. In the [Google Cloud console](https://console.cloud.google.com) create a
   project and enable the **Google Calendar API**.
2. Configure the consent screen, with `<SITE_URL>` as home page and
   `<SITE_URL>/privacy/` as privacy policy, and **publish the app**. In "Testing", Google ends
   the calendar connection after 7 days.
3. Create an OAuth client of type "Web application" with these redirect URIs:
   - `<SITE_URL>/accounts/google/login/callback/`
   - `<SITE_URL>/admin/booking/calendarconnection/callback/`
4. Put the client id and secret into `.env` and restart.
5. In the admin open **Calendar → Connect Google Calendar**, then choose which calendars
   of the account block time.

Appointments are added to a calendar of their own, "Reservas", which the app creates in
that account. This way it needs no access to other events, only to when you are busy, and
Google asks for no verification.

Events shown as "Busy" block bookings in all rooms; events shown as "Free" do
not. Google creates all-day events as "Free" unless you change that. Appointments
are copied to their calendar, but changes to them have to be made in the admin. If
Google cannot be reached, nobody can book, so that no blocker is missed.

The calendar token is stored unencrypted in the database: protect your backups.

## Metrics

`/metrics` needs `METRICS_TOKEN` as a bearer token (`authorization.credentials` in
the Prometheus configuration). It covers the web container, not the worker.

## Translations

Edit `locale/*/LC_MESSAGES/django.po` and run `mise run messages` (needs gettext).
Missing texts of the admin itself are in `locale_unfold`. Names and descriptions of services are translated in the admin.

## Releases

Every pull request runs the tests and starts the Docker image for amd64 and arm64.
Pushing a tag does the same and then publishes `ghcr.io/jadolg/reservas`:

    git tag v1.0.0 && git push origin v1.0.0

Creating a release on GitHub with a new tag works too. The tag can be `1.0.0` or
`v1.0.0`; the image is `v1.0.0` either way.

## License

Copyright (c) 2027 Jorge Alberto Díaz Orozco. Licensed under the
[GNU General Public License v3.0](LICENSE), without any warranty.
