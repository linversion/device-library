CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY,kind TEXT NOT NULL,alias TEXT NOT NULL,
  spec TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'offline',fence INTEGER NOT NULL DEFAULT 0,
  observation TEXT NOT NULL DEFAULT '{}',observed REAL,version INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS emulator_retention(device TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
  expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS bindings(id INTEGER PRIMARY KEY,device TEXT,observation TEXT,epoch TEXT,at REAL);
CREATE TABLE IF NOT EXISTS requests(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE,
  borrower TEXT,session TEXT,request_key TEXT,body TEXT,state TEXT,deadline REAL,created REAL,
  UNIQUE(borrower,session,request_key));
CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY,request TEXT UNIQUE REFERENCES requests(id),
  device TEXT REFERENCES devices(id),borrower TEXT,session TEXT,token_hash TEXT,fence INTEGER,
  epoch TEXT,state TEXT,start REAL,heartbeat REAL,deadline REAL,maximum REAL,reason TEXT,closed_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS occupied_device ON leases(device) WHERE state != 'closed';
CREATE TABLE IF NOT EXISTS claims(key TEXT PRIMARY KEY,device TEXT,state TEXT,operation TEXT);
CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,device TEXT,lease TEXT,kind TEXT,
  state TEXT,epoch TEXT,fence INTEGER,observation TEXT,result TEXT,created REAL);
CREATE TABLE IF NOT EXISTS handoffs(id TEXT PRIMARY KEY,lease TEXT,operation TEXT,fence INTEGER,
  epoch TEXT,state TEXT,ack TEXT,source TEXT,created REAL);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,at REAL,epoch TEXT,
  type TEXT,device TEXT,lease TEXT,request TEXT,operation TEXT,payload TEXT);
