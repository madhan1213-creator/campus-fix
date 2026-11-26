"""One-time secure initialization script for CampusFix admin and initial technician accounts."""
import getpass
import os
import db


def main() -> None:
    db.init_db(db.get_db_path())
    conn = db.get_connection(db.get_db_path())
    try:
        admin_username = (os.environ.get("ADMIN_USERNAME") or "campusadmin").strip()
        admin_password = os.environ.get("ADMIN_PASSWORD") or getpass.getpass(
            f"Enter password for admin '{admin_username}' (leave blank to skip): "
        )
        tech_username = (os.environ.get("TECH_USERNAME") or "technician01").strip()
        tech_password = os.environ.get("TECH_PASSWORD") or getpass.getpass(
            f"Enter password for technician '{tech_username}' (leave blank to skip): "
        )

        now_iso = db.utc_now_iso()
        if admin_password:
            exists = conn.execute(
                "SELECT user_id FROM users WHERE LOWER(username) = ?",
                (admin_username.lower(),),
            ).fetchone()
            if exists:
                print(f"Admin '{admin_username}' already exists; skipping.")
            else:
                conn.execute(
                    """
                    INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, year, created_at)
                    VALUES (?, ?, ?, ?, 'admin', 'IT Operations', 1, 1, '', ?)
                    """,
                    ("Campus Admin", f"{admin_username}@campus.com", admin_username, db.hash_password(admin_password), now_iso),
                )
                print(f"Created admin '{admin_username}'.")

        if tech_password:
            exists = conn.execute(
                "SELECT user_id FROM users WHERE LOWER(username) = ?",
                (tech_username.lower(),),
            ).fetchone()
            if exists:
                print(f"Technician '{tech_username}' already exists; skipping.")
            else:
                conn.execute(
                    """
                    INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, year, created_at)
                    VALUES (?, ?, ?, ?, 'technician', 'IT Support', 1, 1, '', ?)
                    """,
                    ("Initial Technician", f"{tech_username}@campus.com", tech_username, db.hash_password(tech_password), now_iso),
                )
                print(f"Created technician '{tech_username}'.")

        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    main()
