"""Pass A29 follow-up: people:masa (Chad) and people:massa (Cameroon) are the same Masa/Massa
people; merge the Chad link into people:massa and close the duplicate queue item."""
import sqlite3
c = sqlite3.connect("/home/user/qwen/cuisine.db")
c.execute("DELETE FROM people_country WHERE people_id='people:masa' AND country_id='country:TD'")
c.execute("INSERT OR IGNORE INTO people_country VALUES ('people:massa','country:TD','Mayo-Kebbi (Logone valley)','minority','source')")
c.execute("UPDATE queue SET status='done', reason='duplicate of people:massa (merged)' WHERE item='people:masa' AND status='pending'")
c.commit()
print(c.execute("SELECT * FROM people_country WHERE people_id='people:massa'").fetchall())
