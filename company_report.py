"""Internal company view of driver pay, load confirmation amounts and fuel."""
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from urllib.parse import urlencode

from flask import request, redirect, send_file
from driver_statement import amount, calculate, render_statement


def company_totals(loads, fuel, start):
    confirmations=[]
    for load in loads:
        value=amount(load['rate'],optional=True)
        confirmations.append(dict(load_no=load['load_no'],date=load['pickup_date'],
                                  amount=value.quantize(Decimal('.01'),rounding=ROUND_HALF_UP) if value is not None else None))
    complete=all(r['amount'] is not None for r in confirmations)
    total=sum((r['amount'] for r in confirmations if r['amount'] is not None),Decimal('0'))
    earlier=[r for r in fuel if r['purchased_on']<start]
    within=[r for r in fuel if r['purchased_on']>=start]
    receipts=[r for r in within if r.get('receipt_id')]
    return dict(confirmations=confirmations,confirmation_total=total if complete else None,
                within_gallons=sum((Decimal(r['gallons']) for r in within),Decimal('0')),
                within_cost=Decimal(sum(r['cents'] for r in within))/100,
                receipt_count=len(receipts),receipt_gallons=sum((Decimal(r['gallons']) for r in receipts),Decimal('0')),
                receipt_cost=Decimal(sum(r['cents'] for r in receipts))/100,
                fuel=fuel,gallons=sum((Decimal(r['gallons']) for r in fuel),Decimal('0')),
                fuel_cost=Decimal(sum(r['cents'] for r in fuel))/100,
                earlier_gallons=sum((Decimal(r['gallons']) for r in earlier),Decimal('0')),
                earlier_cost=Decimal(sum(r['cents'] for r in earlier))/100)



def fuel_mileage_comparison(pay, gallons):
    # Mileage completeness is independent of whether a driver's pay rate is set.
    miles=pay['miles'] if all(item['total_miles'] is not None for item in pay['items']) else None
    expected=miles/Decimal('6') if miles is not None else None
    difference=(gallons-expected).quantize(Decimal('.001'),rounding=ROUND_HALF_UP) if expected is not None else None
    if difference==0:difference=Decimal('0.000')
    return dict(paid_miles=miles,gallons_at_six_mpg=expected,fuel_gallon_difference=difference,
                fuel_difference_color=('#b91c1c' if difference<0 else '#15803d' if difference>0 else '#444444') if difference is not None else '#444444')


def register_company_report(app,query,query_one,page,esc,controls,statement_data,save_miles):
    def error(message):
        return page(f"<div class='card'><h1>Company Report</h1><p role='alert'>{esc(message)}</p><a href='/company-report'>Back to Company Report</a></div>"),400

    def context():
        driver,start,end,loads,info,trips,adjustments=statement_data()
        all_loads,all_trips=loads,trips
        excluded_loads=[row for row in all_loads if request.values.get(f"omit_load_{row['id']}")=='1']
        included=[(load,trip) for load,trip in zip(all_loads,all_trips)
                  if request.values.get(f"omit_load_{load['id']}")!='1']
        loads=[load for load,trip in included]
        trips=[trip for load,trip in included]
        info['trucks']=', '.join(sorted({row['truck_unit'] for row in loads if row['truck_unit']}))
        fuel=[dict(r) for r in query('''SELECT f.* FROM fuel_transactions f
            WHERE NOT EXISTS (SELECT 1 FROM fuel_receipts r WHERE r.transaction_id=f.id AND r.is_discarded=1) AND (f.driver_id=? OR (f.driver_id IS NULL AND f.card=? AND f.card!=''))
              AND f.purchased_on<=? AND (f.purchased_on>=? OR NOT EXISTS
                (SELECT 1 FROM driver_fuel_report_items i WHERE i.transaction_id=f.id AND i.active=1))
            ORDER BY f.purchased_on,f.transaction_no,f.id''',(driver['id'],driver['fuel_card'] or '',end,start))]
        all_fuel=fuel
        excluded=[row for row in all_fuel if request.values.get('omit_fuel_'+row['id'])=='1']
        fuel=[row for row in all_fuel if request.values.get('omit_fuel_'+row['id'])!='1']
        company=company_totals(loads,fuel,start)
        company['all_loads']=all_loads
        company['all_trips']=all_trips
        company['excluded_loads']=excluded_loads
        company['all_fuel']=all_fuel
        company['excluded_fuel']=excluded
        pay=calculate(trips,info['pay_rate'],adjustments)
        company.update(fuel_mileage_comparison(pay,company['gallons']))
        company['total_costs']=(pay['check']+company['fuel_cost']) if pay['check'] is not None else None
        company['balance']=(company['confirmation_total']-company['total_costs']) if company['confirmation_total'] is not None and company['total_costs'] is not None else None
        info['report_title']='Company Report'
        info['company_report']=company
        if driver['is_deleted']:
            info['notes']='Historical report for a deleted driver profile. Fuel saved to a current driver profile is not included. Select the current driver profile for current receipts.'
        if excluded_loads:
            note=f"Excluded from this company report only: {len(excluded_loads)} load(s). Their confirmation amounts, miles and mileage pay are not included. Saved loads are unchanged. Fuel and report adjustments use their own selections."
            info['notes']=' '.join(filter(None,[info.get('notes',''),note]))
        if excluded:
            excluded_cost=Decimal(sum(row['cents'] for row in excluded))/100
            note=f"Excluded from this company report only: {len(excluded)} fuel entry(s), ${excluded_cost:,.2f}. Their gallons and costs are not included; saved receipts and fuel history are retained."
            info['notes']=' '.join(filter(None,[info.get('notes',''),note]))
        if not request.values.get('statement_no','').strip():
            info['statement_no']=f"CO-{driver['id']}-{start.replace('-','')}-{end.replace('-','')}"
        return driver,start,end,loads,info,trips,adjustments,company

    def money(value):
        return f'${value:,.2f}' if value is not None else 'Not set — incomplete'

    @app.route('/company-report')
    def company_report():
        driver_id=request.args.get('driver_id','')
        start=request.args.get('start','');end=request.args.get('end','')
        drivers=query('SELECT id,name,is_deleted FROM drivers WHERE COALESCE(is_deleted,0)=0 OR id=? ORDER BY name,id',(int(driver_id) if driver_id.isdigit() else -1,))
        opts="<option value=''>Select driver</option>"+''.join(f"<option value='{d['id']}' {'selected' if str(d['id'])==driver_id else ''}>{esc(d['name'])}{' — Deleted profile (historical)' if d['is_deleted'] else ''}</option>" for d in drivers)
        notice=''
        chosen=next((d for d in drivers if str(d['id'])==driver_id),None)
        if chosen and chosen['is_deleted']:
            alternatives=[d for d in drivers if not d['is_deleted'] and d['name'].strip().lower()==chosen['name'].strip().lower()]
            links=' '.join(f"<a href='/company-report?{urlencode(dict(driver_id=d['id'],start=start,end=end))}'>Use current profile for {esc(d['name'])}</a>" for d in alternatives)
            notice=f"<p role='alert'>This is a deleted driver profile. Current approved receipts belong to the current profile. {links}</p>"
        report=''
        if driver_id and start and end:
            try:
                driver,start,end,loads,info,trips,adjustments,company=context()
                pay=calculate(trips,info['pay_rate'],adjustments)
            except (ValueError,TypeError) as exc:
                return error(str(exc))
            summary=[('Total confirmation amounts',money(company['confirmation_total'])),
                     ('Driver mileage pay',money(pay['pay'])),('Credits / deductions',money(pay['adjustments'])),
                     ('Driver check amount',money(pay['check'])),('Fuel gallons (purchased)',f"{company['gallons']:,.3f}"),
                     ('Total fuel cost',money(company['fuel_cost'])),
                     ('Fuel gallons in selected dates',f"{company['within_gallons']:,.3f}"),
                     ('Fuel cost in selected dates',money(company['within_cost'])),
                     ('Earlier unreported fuel cost',money(company['earlier_cost'])),
                     ('Total costs (driver check + fuel)',money(company['total_costs'])),
                     ('Company balance after costs',money(company['balance']))]
            totals=''.join(f'<tr><th>{label}</th><td>{value}</td></tr>' for label,value in summary)
            fmt_gallons=lambda value:f"{value:,.3f}" if value is not None else 'Incomplete - missing trip miles'
            fmt_miles=lambda value:f"{value:,.2f}" if value is not None else 'Incomplete - missing trip miles'
            difference=company['fuel_gallon_difference']
            difference_text=(f"{difference:+,.3f}" if difference else '0.000') if difference is not None else 'Incomplete - missing trip miles'
            comparison=f"""<h2>Fuel Mileage Comparison</h2><table>
              <tr><th>Total miles paid to driver (loaded + empty)</th><td>{fmt_miles(company['paid_miles'])}</td></tr>
              <tr><th>Gallon allowance at 6 miles per gallon</th><td>{fmt_gallons(company['gallons_at_six_mpg'])}</td></tr>
              <tr><th>Fuel gallons in this report</th><td>{company['gallons']:,.3f}</td></tr>
              <tr><th>Gallons difference (used minus allowance)</th><td id='fuel-gallon-difference' style='color:{company['fuel_difference_color']};font-weight:bold;'>{difference_text} gallons</td></tr></table>
              <p>Difference = fuel gallons in this report - (total paid miles / 6). Report fuel includes earlier unreported purchases. Gallons are recorded purchases, not a tank measurement. Negative is red; positive is green; zero is neutral.</p>"""
            miles=''
            all_pay=calculate(company['all_trips'],info['pay_rate'],[])
            for load,trip in zip(company['all_loads'],all_pay['items']):
                omitted=request.args.get(f"omit_load_{load['id']}")=='1'
                checkbox=f"<label><input form='company-report-form' type='checkbox' style='width:auto;' name='omit_load_{load['id']}' value='1' {'checked' if omitted else ''}> Exclude from this report</label>"
                fmt=lambda x:f'{x:,.2f}' if x is not None else 'Not set'
                miles+=f"""<tr><td>{checkbox}<strong>{'Excluded' if omitted else 'Included'}</strong></td><td>{esc(load['load_no'])}</td><td>{esc(trip['date'])}</td><td>{esc(trip['route'])}</td>
                  <td>{fmt(trip['loaded'])}</td><td><input form='company-report-form' name='empty_miles_{load['id']}'
                  aria-label='Empty miles for load {load['id']}' type='number' min='0' step='0.01' value='{esc(load['empty_miles'] or '0')}'></td>
                  <td>{fmt(trip['total_miles'])}</td><td>{'Excluded' if omitted else money(trip['pay'])}</td></tr>"""
            customers={r['id']:r['name'] for r in query('SELECT id,name FROM customers')}
            detail=''.join('<tr>'+''.join(f'<td>{esc(load[key])}</td>' for key in
                ['load_no','customer_name','origin','origin_zip','optional_stop_1','optional_stop_1_zip','optional_stop_2','optional_stop_2_zip','destination','destination_zip'])+
                f"<td>{money(amount(load['rate'],optional=True))}</td><td>{esc(load['status'])}</td></tr>" for load in
                [dict(load,customer_name=customers.get(load['customer_id'],'')) for load in loads])
            fuel_rows=''
            for row in company['all_fuel']:
                receipt=f"<a href='/fuel/receipts/{esc(row['receipt_id'])}'>View receipt</a>" if row['receipt_id'] else 'Imported fuel'
                omitted=request.args.get('omit_fuel_'+row['id'])=='1'
                checkbox=f"<label><input form='company-report-form' type='checkbox' style='width:auto;' name='omit_fuel_{esc(row['id'])}' value='1' {'checked' if omitted else ''}> Exclude from this report</label>"
                fuel_rows+=f"<tr><td>{checkbox}<strong>{'Excluded' if omitted else 'Included'}</strong></td><td>{esc(row['purchased_on'])}</td><td>{esc(row['transaction_no'])}</td><td>{esc(row['merchant'])}<br>{esc(row['location'])}</td><td>{esc(row['gallons'])}</td><td>{money(Decimal(row['cents'])/100)}</td><td>{'Earlier unreported fuel' if row['purchased_on']<start else 'Within date range'}</td><td>{receipt}</td></tr>"
            rate=f"${pay['rate']:.4f} per mile" if pay['rate'] is not None else 'Not set in driver profile'
            report=f"""<div class='card'><h2>{esc(driver['name'])} — Company Report</h2><p>{start} through {end} · Driver rate: {rate}</p>
              <table>{totals}</table>{comparison}<p>Confirmation amounts use each load's saved rate; they do not indicate whether the broker has paid.</p>
              <p>Fuel totals include {money(company['earlier_cost'])} and {company['earlier_gallons']:,.3f} gallons of earlier unreported fuel.
              Fuel is shown separately and does not reduce the driver check amount.</p>
              <p>Company balance = total confirmation amounts − driver check amount − total fuel cost. The driver check already includes credits and deductions, so those adjustments are not counted twice. Other company expenses are not recorded in this report.</p>
              <h2>Paid Miles for This Report</h2>
              <p>Check Exclude from this report beside a load, then click Apply Load Selection to recalculate confirmation amounts, miles, driver pay and company balance. Uncheck it to include it again. These choices also apply to the PDF and stay when you switch tabs. {len(loads)} load(s) included; {len(company['excluded_loads'])} load(s) excluded. Fuel purchases and credits / deductions are selected separately.</p>
              <button form='company-report-form' formaction='/company-report' formmethod='get'>Apply Load Selection</button>
              <div style='overflow:auto;'><table><tr><th>Report selection</th><th>Trip #</th><th>Pickup date</th><th>Route</th><th>Loaded miles</th><th>Empty miles</th><th>Total miles</th><th>Driver pay</th></tr>{miles or '<tr><td colspan="8">No trips in the selected date range.</td></tr>'}</table></div>
              <h2>Trip Details / Confirmation Amounts</h2><div style='overflow:auto;'><table><tr><th>Load #</th><th>Customer</th><th>Origin</th><th>Origin ZIP</th><th>Stop 1</th><th>Stop 1 ZIP</th><th>Stop 2</th><th>Stop 2 ZIP</th><th>Destination</th><th>Destination ZIP</th><th>Confirmation amount</th><th>Status</th></tr>{detail}</table></div>
              <h2>Fuel Purchases</h2><p>{company['receipt_count']} approved scanned receipt(s) in selected dates: {company['receipt_gallons']:,.3f} gallons / {money(company['receipt_cost'])}.</p><p>Gallons and costs come from saved receipts/imports. Within-date purchases are shown even if already included in a fuel report. Older purchases are included only when no prior report covers them.</p>
              <p>Check Exclude from this report beside any fuel purchase that does not belong, then click Apply Fuel Selection to recalculate. Uncheck it to include it again. Receipts stay saved; these choices also apply to the PDF and stay when you switch tabs. {len(company['excluded_fuel'])} entry(s) excluded.</p>
              <button form='company-report-form' formaction='/company-report' formmethod='get'>Apply Fuel Selection</button>
              <div style='overflow:auto;'><table><tr><th>Report selection</th><th>Purchase date</th><th>Transaction</th><th>Station / location</th><th>Gallons</th><th>Fuel cost</th><th>Coverage</th><th>Receipt</th></tr>{fuel_rows or '<tr><td colspan="8">No matching fuel purchases found.</td></tr>'}</table></div>
              <p>Previewing or downloading this company report does not mark fuel as reported. Record coverage in Fuel Reports after reviewing it.</p></div>"""
        return page(f"""<div class='card'><h1>Company Report</h1>{notice}
          <form id='company-report-form' method='post' action='/company-report/pdf'>
            <label>Driver<select name='driver_id' required>{opts}</select></label>
            <label>Start date<input type='date' name='start' value='{esc(start)}' required></label>
            <label>End date<input type='date' name='end' value='{esc(end)}' required></label>
            {controls()}<button>Run / Download Company PDF</button>
            <button formaction='/company-report' formmethod='get'>Load Trips / Enter Miles</button>
            <button data-rerun-company-report formaction='/company-report' formmethod='get'>Rerun Report</button>
            <button type='button' data-undo-company-exclusions disabled>Undo Exclusion Change</button>
            <button formaction='/company-report/miles' formmethod='post'>Save Miles</button>
            <button type='button' data-clear-report>Clear Entry</button></form>
          <p>Uses the same driver profile, Trip Details Total Miles, empty miles, pay rate, credits and deductions as Driver Report, with confirmation and fuel totals added.</p>
          <p>Rerun Report recalculates using the current trip and fuel exclusions. Undo Exclusion Change restores the previous selection for this driver and date range. Saved loads and receipts are unchanged.</p>
          <p>Load trips to enter empty miles, then run the company PDF.</p></div>{report}""")

    @app.route('/company-report/miles',methods=['POST'])
    def company_report_miles():
        try:
            driver,start,end,loads,info,trips,adjustments,company=context()
            save_miles(driver,loads)
        except (ValueError,TypeError) as exc:
            return error(str(exc))
        params=dict(driver_id=driver['id'],start=start,end=end)
        params.update({f"omit_load_{row['id']}":'1' for row in company['excluded_loads']})
        params.update({'omit_fuel_'+row['id']:'1' for row in company['excluded_fuel']})
        return redirect('/company-report?'+urlencode(params))

    @app.route('/company-report/pdf',methods=['GET','POST'])
    def company_report_pdf():
        try:
            driver,start,end,loads,info,trips,adjustments,company=context()
            output=render_statement(info,trips,adjustments)
            if request.method=='POST':
                save_miles(driver,loads)
        except (ValueError,TypeError) as exc:
            return error(str(exc))
        return send_file(BytesIO(output),mimetype='application/pdf',as_attachment=True,
                         download_name=f"company_report_driver_{driver['id']}_{start}_to_{end}.pdf")
