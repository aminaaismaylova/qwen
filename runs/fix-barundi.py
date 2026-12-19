"""User decision (Pass A16): one people:barundi card for all Kirundi speakers of Burundi,
no Hutu/Tutsi split (same as Banyarwanda in Rwanda). Twa stay separate."""
import sqlite3
c = sqlite3.connect("/home/user/qwen/cuisine.db")
c.execute("DELETE FROM people_country WHERE people_id IN ('people:hutu','people:tutsi') AND country_id='country:BI'")
c.execute("INSERT OR IGNORE INTO people_country VALUES ('people:barundi','country:BI',"
          "'nationwide; all Kirundi speakers (shared food tradition, no ethnic split recorded)','majority','source')")
c.execute("UPDATE queue SET item='people:barundi', reason='majority people in Burundi (replaces hutu/tutsi items; user decision)' WHERE item='people:hutu' AND status='pending'")
c.execute("UPDATE queue SET status='done', reason='covered by people:barundi (user decision; no card)' WHERE item='people:tutsi' AND status='pending'")
c.commit()
print(c.execute("SELECT id,item,status,reason FROM queue WHERE id IN (1037,1038)").fetchall())
