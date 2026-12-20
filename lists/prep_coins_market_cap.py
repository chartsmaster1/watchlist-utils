import pandas as pd
from requests import Request, Session
from requests.exceptions import ConnectionError, Timeout, TooManyRedirects
import json
import logging
import os
from pathlib import Path


logging.basicConfig(filename='error.log', filemode='w', format='%(levelname)s - %(message)s')

url = 'https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest'
parameters = {
  'start':'1',
  'limit':'1000',
  'convert':'USD'
}
MIN_ROWS = 900
DATA_DIR = Path(__file__).resolve().parent.parent / 'public' / 'data'
CONFIG_PATH = Path(__file__).resolve().parent.parent / 'config.json'

def _stable(d):
    if 'stablecoin' in d['tags']:
        return True
    else:
        return False

def _handle_ticker(tkr):
    if 'USD' in tkr:
        return tkr
    return tkr + 'USD'        


def read_prep_coins():

    coinlist = []
    skipped_rows = 0
    try:
        api_key = os.environ.get('CMC_API_KEY')
        if not api_key and CONFIG_PATH.exists():
            with open(CONFIG_PATH) as config_file:
                config = json.load(config_file)
            api_key = config.get('CMC_API_KEY')
        if not api_key:
            raise ValueError('Missing CMC_API_KEY environment variable or config.json value')
        session = Session()
        session.headers.update({
            'Accepts': 'application/json',
            'X-CMC_PRO_API_KEY': api_key,
        })
        response = session.get(url, params=parameters, verify=True, timeout=30)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data.get('data'), list):
            raise ValueError('CoinMarketCap response has no data list')
        for d in data['data']:
            try:
                coinlist.append({
                    'Rank': d['cmc_rank'],
                    'Name': ' '.join(str(d['name']).split()),
                    'Ticker': _handle_ticker(d['symbol']),
                    'MarketCap': d['quote']['USD']['market_cap'],
                    'Stablecoin': _stable(d)
                })
                    
                    
            except Exception as e:
                skipped_rows += 1
                print(f'Skipping bad CoinMarketCap row: {e}')
        
        if skipped_rows:
            print(f'Skipped {skipped_rows} bad CoinMarketCap row(s).')

        if len(coinlist) < MIN_ROWS:
            raise ValueError(
                f'CoinMarketCap returned only {len(coinlist)} rows; expected at least {MIN_ROWS}')

    except (ConnectionError, Timeout, TooManyRedirects) as e:
        logging.error(str(e))

    if len(coinlist) > 0:
        try:
            file_path = DATA_DIR / 'coins.json'
            with open(file_path, 'w') as fp:
                json.dump(coinlist, fp)

            print('CMC data read and json write was successfull.')

            try:
                df = pd.read_json(file_path, dtype=str, encoding='utf-8')
                df['Rank'] = df['Rank'].astype(int)
                df['MarketCap'] = df['MarketCap'].astype(float)
                df.sort_values(by='Rank', inplace=True)
                df.to_csv(DATA_DIR / 'coins.csv', index=False, encoding='utf-8-sig')
                print('CMC data read and csv write was successfull.')

            except Exception as e:
                logging.error(str(e))
                print('Failed to save CMC data to csv.')
                raise

        except Exception as e:
            logging.error(str(e))
            print('Failed to read & save CMC data.')
            raise

    else:
        logging.error('read api return null.')
        print('CMC data read failed.')
        raise ValueError('CoinMarketCap returned no rows')


if __name__ == '__main__':
    
    read_prep_coins()