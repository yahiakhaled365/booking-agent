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

## 5. Start with four booking tools

Checking availability and listing my bookings cover the two reads. Booking
and cancelling cover the two writes. Listing bookings lets a patient choose
by doctor and time without having to remember a booking ID.

## 6. Limit database waits and retries

A five-second PostgreSQL statement timeout limits how long a query can wait
on a busy slot. Two retries after short pauses give temporary failures time
to clear. A statement can run three times, so the entire call can take longer
than five seconds. Invalid arguments and booking conflicts fail immediately.

## 7. Take patient identity from the session

The system supplies the patient ID separately. No tool schema accepts it,
and validation rejects extra arguments. This prevents a prompt from switching
the patient whose appointments a tool can read or change.

## 8. Stop after eight model calls

Eight steps allow several lookups and a final answer while bounding the cost
of a confused agent. Repeated identical tool calls stop the loop sooner.

## 9. Limit context

Keep the system prompt and the last 12 messages so recent choices remain
available without resending an entire conversation. Cap each tool result at
1,500 characters so long slot lists cannot dominate the prompt. Later rows
may be cut off, so a narrower search may be needed.

## 10. Version the system prompt

A named prompt file makes the instructions used in an experiment easy to
identify and compare. Insert clinic time at runtime so relative dates stay current.

## 11. Use Cerebras Chat Completions

Both configured models support tool calls through the OpenAI Python client.
Keeping the provider format in one wrapper lets the booking tools stay independent.

## 12. Limit requests per model

The models have separate request allowances. A rolling minute per model
reduces rejected requests and counts retries without delaying the other model.

## 13. Check spending and cap output

Check the recorded cost across sessions before each request. Cap completion
tokens to bound the cost of a single answer, including reasoning. The check
cannot reserve money for calls already in flight, so final spending can exceed
the threshold.
