from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import csv
import io
import sqlite3
import re
import pdfplumber
from datetime import datetime

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize database with CORRECT column count (6 columns)
def init_db():
    conn = sqlite3.connect('mpesa.db')
    cursor = conn.cursor()
    
    # Drop old table if it exists to start fresh
    cursor.execute('DROP TABLE IF EXISTS transactions')
    
    # Create table with exactly 6 columns
    cursor.execute('''
        CREATE TABLE transactions (
            id TEXT PRIMARY KEY,
            date TEXT,
            description TEXT,
            amount REAL,
            category TEXT,
            transaction_type TEXT
        )
    ''')
    conn.commit()
    conn.close()
    print("✅ Database initialized with 6 columns")

init_db()

def categorize_transaction(description):
    desc_lower = str(description).lower()
    if 'airtime' in desc_lower:
        return 'Airtime', 'spending'
    elif 'paybill' in desc_lower:
        return 'Bills', 'spending'
    elif 'withdraw' in desc_lower or 'agent' in desc_lower:
        return 'Cash Withdrawal', 'spending'
    elif 'send money' in desc_lower:
        return 'Transfer', 'spending'
    elif 'buy goods' in desc_lower or 'till' in desc_lower:
        return 'Shopping', 'spending'
    elif 'salary' in desc_lower or 'payment received' in desc_lower or 'received from' in desc_lower:
        return 'Income', 'income'
    else:
        return 'Other', 'spending'

def parse_mpesa_pdf(file_content: bytes, password: str = None) -> list:
    """Parse M-Pesa PDF with columns: Receipt No, Completion Time, Details, Transaction Status, Paid In, Withdrawn, Balance"""
    transactions = []
    
    try:
        with pdfplumber.open(io.BytesIO(file_content), password=password) as pdf:
            for page_num, page in enumerate(pdf.pages):
                tables = page.extract_tables()
                
                for table in tables:
                    if not table or len(table) < 2:
                        continue
                    
                    # Find header row
                    headers = []
                    header_row_index = None
                    for idx, row in enumerate(table[:5]):
                        for cell in row:
                            if cell:
                                cell_lower = str(cell).lower()
                                if any(keyword in cell_lower for keyword in ['receipt', 'completion', 'details', 'paid in', 'withdrawn', 'balance']):
                                    headers = row
                                    header_row_index = idx
                                    break
                        if headers:
                            break
                    
                    # Determine column indices
                    details_idx = None
                    paid_in_idx = None
                    withdrawn_idx = None
                    time_idx = None
                    
                    for i, header in enumerate(headers):
                        if not header:
                            continue
                        header_lower = str(header).lower()
                        if 'details' in header_lower:
                            details_idx = i
                        elif 'paid in' in header_lower or 'paidin' in header_lower:
                            paid_in_idx = i
                        elif 'withdrawn' in header_lower:
                            withdrawn_idx = i
                        elif 'completion' in header_lower or 'time' in header_lower:
                            time_idx = i
                    
                    # Default column order if headers not found
                    if details_idx is None:
                        details_idx = 2  # Details is usually column 3 (0-indexed)
                    if paid_in_idx is None:
                        paid_in_idx = 4  # Paid In is usually column 5
                    if withdrawn_idx is None:
                        withdrawn_idx = 5  # Withdrawn is usually column 6
                    if time_idx is None:
                        time_idx = 1  # Time is usually column 2
                    
                    # Parse data rows
                    for row in table:
                        if row == headers or table.index(row) <= header_row_index:
                            continue
                        
                        if not row or len(row) < 6:
                            continue
                        
                        # Extract date from completion time
                        date_str = ""
                        if time_idx < len(row) and row[time_idx]:
                            time_cell = str(row[time_idx])
                            date_match = re.search(r'(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})', time_cell)
                            if date_match:
                                date_str = date_match.group(1)
                        
                        # Extract description
                        description = ""
                        if details_idx < len(row) and row[details_idx]:
                            description = str(row[details_idx])[:200]
                        
                        # Extract amount from Paid In or Withdrawn
                        amount = 0
                        transaction_type = None
                        
                        # Check Withdrawn column (spending)
                        if withdrawn_idx < len(row) and row[withdrawn_idx]:
                            withdrawn_cell = str(row[withdrawn_idx]).strip()
                            if withdrawn_cell and withdrawn_cell != '-' and withdrawn_cell != '':
                                try:
                                    amount_str = withdrawn_cell.replace(',', '').replace('KES', '').strip()
                                    amount = float(amount_str)
                                    transaction_type = 'spending'
                                except:
                                    pass
                        
                        # Check Paid In column (income)
                        if amount == 0 and paid_in_idx < len(row) and row[paid_in_idx]:
                            paid_in_cell = str(row[paid_in_idx]).strip()
                            if paid_in_cell and paid_in_cell != '-' and paid_in_cell != '':
                                try:
                                    amount_str = paid_in_cell.replace(',', '').replace('KES', '').strip()
                                    amount = float(amount_str)
                                    transaction_type = 'income'
                                except:
                                    pass
                        
                        # Skip if no amount found
                        if amount == 0 or not transaction_type:
                            continue
                        
                        # Create transaction record (5 values + id = 6 total)
                        if date_str and description:
                            category, _ = categorize_transaction(description)
                            trans_id = str(hash(f"{date_str}{description}{amount}{page_num}"))[:36]
                            
                            transactions.append({
                                "id": trans_id,
                                "date": date_str,
                                "description": description,
                                "amount": amount,
                                "category": category,
                                "transaction_type": transaction_type
                            })
    
    except Exception as e:
        print(f"PDF parsing error: {e}")
    
    return transactions

def parse_mpesa_csv(file_content: bytes) -> list:
    """Parse M-Pesa CSV file"""
    transactions = []
    text = file_content.decode('utf-8', errors='ignore')
    reader = csv.DictReader(text.splitlines())
    
    for row in reader:
        amount = 0
        transaction_type = None
        
        # Look for amount columns
        for col in row:
            col_lower = col.lower()
            val = row[col]
            if not val or val.strip() == '' or val.strip() == '-':
                continue
                
            if 'withdrawn' in col_lower or 'debit' in col_lower:
                try:
                    amount_str = val.replace(',', '').replace('KES', '').strip()
                    amount = float(amount_str)
                    transaction_type = 'spending'
                    break
                except:
                    pass
            elif 'paid in' in col_lower or 'credit' in col_lower:
                try:
                    amount_str = val.replace(',', '').replace('KES', '').strip()
                    amount = float(amount_str)
                    transaction_type = 'income'
                    break
                except:
                    pass
        
        if amount == 0:
            continue
        
        # Find description
        description = ""
        for col in row:
            if 'details' in col.lower() or 'description' in col.lower():
                description = str(row[col])[:200]
                break
        
        # Find date
        date_str = ""
        for col in row:
            if 'completion' in col.lower() or 'date' in col.lower():
                date_val = str(row[col])
                date_match = re.search(r'(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})', date_val)
                if date_match:
                    date_str = date_match.group(1)
                    break
        
        if date_str and description and amount > 0 and transaction_type:
            category, _ = categorize_transaction(description)
            trans_id = str(hash(f"{date_str}{description}{amount}"))[:36]
            
            transactions.append({
                "id": trans_id,
                "date": date_str,
                "description": description,
                "amount": amount,
                "category": category,
                "transaction_type": transaction_type
            })
    
    return transactions

# API Endpoints
@app.get("/")
def root():
    return {"message": "M-Pesa Portfolio Tracker API", "status": "running"}

@app.post("/upload-csv")
async def upload_csv(file: UploadFile = File(...)):
    if not file.filename.endswith('.csv'):
        raise HTTPException(status_code=400, detail="Only CSV files allowed")
    
    try:
        contents = await file.read()
        transactions = parse_mpesa_csv(contents)
        
        if not transactions:
            raise HTTPException(status_code=400, detail="No valid transactions found in CSV")
        
        conn = sqlite3.connect('mpesa.db')
        cursor = conn.cursor()
        
        count = 0
        for t in transactions:
            cursor.execute(
                "INSERT OR REPLACE INTO transactions (id, date, description, amount, category, transaction_type) VALUES (?, ?, ?, ?, ?, ?)",
                (t['id'], t['date'], t['description'], t['amount'], t['category'], t['transaction_type'])
            )
            count += 1
        
        conn.commit()
        conn.close()
        
        return {"message": f"Successfully uploaded {count} transactions from CSV", "count": count}
    
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error parsing CSV: {str(e)}")

@app.post("/upload-pdf")
async def upload_pdf(file: UploadFile = File(...), password: str = Form(None)):
    if not file.filename.endswith('.pdf'):
        raise HTTPException(status_code=400, detail="Only PDF files allowed")
    
    try:
        contents = await file.read()
        
        transactions = parse_mpesa_pdf(contents, password=password)
        
        if not transactions:
            raise HTTPException(status_code=400, detail="No valid transactions found in PDF")
        
        conn = sqlite3.connect('mpesa.db')
        cursor = conn.cursor()
        
        count = 0
        for t in transactions:
            cursor.execute(
                "INSERT OR REPLACE INTO transactions (id, date, description, amount, category, transaction_type) VALUES (?, ?, ?, ?, ?, ?)",
                (t['id'], t['date'], t['description'], t['amount'], t['category'], t['transaction_type'])
            )
            count += 1
        
        conn.commit()
        conn.close()
        
        return {"message": f"Successfully uploaded {count} transactions from PDF", "count": count}
    
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error parsing PDF: {str(e)}")

@app.get("/transactions")
def get_transactions():
    conn = sqlite3.connect('mpesa.db')
    cursor = conn.cursor()
    cursor.execute("SELECT date, description, amount, category, transaction_type FROM transactions ORDER BY date DESC LIMIT 100")
    rows = cursor.fetchall()
    conn.close()
    
    return [{"date": r[0], "description": r[1], "amount": r[2], "category": r[3], "type": r[4]} for r in rows]

@app.get("/summary")
def get_summary():
    conn = sqlite3.connect('mpesa.db')
    cursor = conn.cursor()
    cursor.execute("SELECT category, SUM(amount) FROM transactions WHERE transaction_type = 'spending' GROUP BY category")
    rows = cursor.fetchall()
    conn.close()
    
    return {"spending": {r[0]: r[1] for r in rows}}

@app.get("/advice")
def get_advice():
    conn = sqlite3.connect('mpesa.db')
    cursor = conn.cursor()
    cursor.execute("SELECT category, SUM(amount) FROM transactions WHERE transaction_type = 'spending' GROUP BY category ORDER BY SUM(amount) DESC LIMIT 1")
    row = cursor.fetchone()
    
    cursor.execute("SELECT SUM(amount) FROM transactions WHERE transaction_type = 'spending'")
    total_row = cursor.fetchone()
    total_spending = total_row[0] if total_row[0] else 0
    
    conn.close()
    
    if row and row[0]:
        category, amount = row
        percent = (amount / total_spending * 100) if total_spending > 0 else 0
        savings = round(amount * 0.2, 0)
        
        advice = f"📊 Your largest expense is **{category}**: KES {amount:,.0f} ({percent:.0f}% of total).\n\n"
        advice += f"💡 **Savings tip**: Reduce {category} spending by 20% to save ~KES {savings:,.0f} per month."
        
        return {"advice": advice}
    
    return {"advice": "Upload a CSV or PDF file to get personalized savings advice."}

@app.delete("/transactions")
def clear_transactions():
    conn = sqlite3.connect('mpesa.db')
    cursor = conn.cursor()
    cursor.execute("DELETE FROM transactions")
    conn.commit()
    conn.close()
    return {"message": "All transactions cleared"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)