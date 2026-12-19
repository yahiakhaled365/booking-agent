# Clinic database decisions

## 1. Use PostgreSQL over SQLite

The planned simulation has 350 sessions that may try to book at the same time.
SQLite permits only one writer at a time. PostgreSQL can handle concurrent
writes to different rows. A transaction can reserve a slot and create its
booking atomically, so both changes succeed or both roll back. A unique index
prevents two confirmed bookings for one slot. PostgreSQL roles will let us
grant the API only the permissions it needs later.

## 2. Start with 20 patients, 3 doctors and 105 slots

Twenty fictional patients and three specialties provide variety while keeping
the records small enough to check by hand. Each doctor has seven slots per
working day for five days. With 21 slots already booked, 84 remain available.
That scarcity helps create booking conflicts in the simulation.

## 3. Use psycopg directly

Plain SQL keeps the tables, constraints and queries visible in the code.
Skipping an ORM leaves fewer layers to understand when tracing a booking
from Python to PostgreSQL.

## 4. Fill missing slots at API startup

After seeding, reuse the clinic schedule to add free slots for the next five
working days. PostgreSQL skips existing doctor and time pairs, preserving
bookings and past slots. This keeps setup simple, but the calendar advances
only when the API starts.
