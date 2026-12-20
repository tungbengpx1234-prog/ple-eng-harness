import openpyxl

wb = openpyxl.load_workbook('/filesystem/Queue/2025-07-14_Active_Queue_Report.xlsx')
ws = wb['Active Queue']

total_capacity = 0.0
for row in ws.iter_rows(min_row=2, values_only=True):  # Skip header
    if row[4] == 'ALN-108':
        cap_str = row[3].strip()
        if 'MW' in cap_str:
            total_capacity += float(cap_str.replace('MW', '').strip())
        elif 'kW' in cap_str:
            total_capacity += float(cap_str.replace('kW', '').strip()) / 1000.0

print(f'Total queued capacity on ALN-108 as of 07/14/2025: {total_capacity:.3f} MW')
