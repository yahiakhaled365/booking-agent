from app.db import connect
from app.seed import initialize


def test_seed_twice() -> None:
    """Check repeated startup in an isolated schema without changing clinic data."""
    with connect() as db:
        db.execute("CREATE SCHEMA seed_test")
        db.execute("SET LOCAL search_path TO seed_test")
        initialize(db)
        initialize(db)

        assert db.execute("SELECT count(*) FROM patients").fetchone() == (20,)
        assert db.execute("SELECT count(*) FROM doctors").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM slots").fetchone() == (105,)
        assert db.execute("SELECT count(*) FROM bookings").fetchone() == (21,)
        assert db.execute(
            "SELECT count(*) FROM slots WHERE status = 'booked'"
        ).fetchone() == (21,)
        mismatches = db.execute("""
            SELECT s.id FROM slots s
            LEFT JOIN bookings b ON b.slot_id = s.id AND b.status = 'confirmed'
            GROUP BY s.id
            HAVING count(b.id) <> CASE WHEN s.status = 'booked' THEN 1 ELSE 0 END
        """).fetchall()
        assert mismatches == []
        db.rollback()
