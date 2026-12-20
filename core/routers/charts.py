import logging
import base64
import io
import matplotlib.lines as mlines
import matplotlib.pyplot as plt
import mplfinance as mpf
import pandas as pd
import warnings
from fastapi import APIRouter, HTTPException
from ta.trend import IchimokuIndicator
from ta.momentum import RSIIndicator
from ta.volatility import BollingerBands
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/chart/image/{stock_code}")
async def get_chart_image(stock_code: str, period: str = "1M"):
    try:
        # 1. 키움 API에서 데이터 가져오기
        chart_data = await kiwoom_api.get_stock_chart_data(stock_code, "1D")
        
        if not chart_data:
            raise HTTPException(status_code=404, detail="차트 데이터가 없습니다")
        
        # 2. DataFrame으로 변환 (chart_data는 이미 리스트)
        df = pd.DataFrame(chart_data)
        
        # 3. 날짜 컬럼을 인덱스로 설정
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df.set_index('timestamp', inplace=True)
        
        # 3-1. 기간에 따른 데이터 필터링
        df = df.sort_index()
        if period == "1Y":
            df = df.tail(250)  # 1년치 데이터 (약 250 거래일)
        elif period == "1M":
            df = df.tail(30)   # 1개월치 데이터
        elif period == "1W":
            df = df.tail(7)    # 1주치 데이터
        else:
            df = df.tail(500)  # 기본값 (약 2년치)
        
        # 4. mplfinance에 필요한 컬럼명으로 변경
        df = df.rename(columns={
            'open': 'Open',
            'high': 'High', 
            'low': 'Low',
            'close': 'Close',
            'volume': 'Volume'
        })
        
        # 4-1. 일목균형표 데이터 생성 (경고 억제)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            id_ichimoku = IchimokuIndicator(high=df['High'], low=df['Low'], visual=True, fillna=True)
            df['span_a'] = id_ichimoku.ichimoku_a()
            df['span_b'] = id_ichimoku.ichimoku_b()
            df['base_line'] = id_ichimoku.ichimoku_base_line()
            df['conv_line'] = id_ichimoku.ichimoku_conversion_line()
        
        # 5. 색상 설정
        mc = mpf.make_marketcolors(
            up="red",
            down="blue",
            volume="inherit"
        )
        
        # 6. 일목균형표 그래프 추가
        added_plots = [
            mpf.make_addplot(df['span_a'], color='orange', alpha=0.7, width=1.5),
            mpf.make_addplot(df['span_b'], color='purple', alpha=0.7, width=1.5),
            mpf.make_addplot(df['base_line'], color='green', alpha=0.8, width=2),
            mpf.make_addplot(df['conv_line'], color='red', alpha=0.8, width=2)
        ]
        
        # 7. 스타일 설정
        s = mpf.make_mpf_style(
            base_mpf_style="charles",
            marketcolors=mc,
            gridaxis='both',
            y_on_right=True,
            facecolor='white',
            edgecolor='black'
        )
        
        # 8. 차트 생성 (메모리에 저장)
        buf = io.BytesIO()
        fig, axes = mpf.plot(
            data=df,
            type='candle',
            style=s,
            figratio=(18, 10),  # 차트 크기 증가
            mav=(20, 60),  # 이동평균 20일선, 60일선으로 변경
            volume=True,
            scale_width_adjustment=dict(volume=0.6, candle=1.2),
            addplot=added_plots,
            savefig=dict(fname=buf, format='png', dpi=200, bbox_inches='tight'),  # DPI 증가
            returnfig=True,
            tight_layout=True
        )
        
        # 8-1. 범례 추가 (수정된 버전)
        if fig and axes and len(axes) > 0:
            try:
                # 메인 차트에 범례 추가 - mlines.Line2D 사용
                legend_elements = [
                    mlines.Line2D([0], [0], color='orange', lw=2, alpha=0.7, label='선행스팬A'),
                    mlines.Line2D([0], [0], color='purple', lw=2, alpha=0.7, label='선행스팬B'),
                    mlines.Line2D([0], [0], color='green', lw=2, alpha=0.8, label='기준선'),
                    mlines.Line2D([0], [0], color='red', lw=2, alpha=0.8, label='전환선'),
                    mlines.Line2D([0], [0], color='blue', lw=1, label='20일 이평선'),
                    mlines.Line2D([0], [0], color='orange', lw=1, label='60일 이평선')
                ]
                
                axes[0].legend(
                    handles=legend_elements,
                    loc='upper left',
                    fontsize=10,
                    frameon=True,
                    fancybox=True,
                    shadow=True,
                    ncol=3,
                    bbox_to_anchor=(0, 1)
                )
            except Exception as legend_error:
                logger.warning(f"Legend 설정 오류: {legend_error}")
        
        buf.seek(0)
        
        # 9. 이미지를 base64로 인코딩
        img_base64 = base64.b64encode(buf.getvalue()).decode('utf-8')
        buf.close()
        
        # matplotlib figure 메모리 정리
        if fig:
            plt.close(fig)
        
        return {"image": f"data:image/png;base64,{img_base64}"}
        
    except Exception as e:
        logger.error(f"차트 생성 오류: {e}")
        raise HTTPException(status_code=500, detail=f"차트 생성 실패: {str(e)}")

@router.get("/chart/strategy/{stock_code}/{strategy_type}")
async def get_strategy_chart(stock_code: str, strategy_type: str, period: str = "1M"):
    """특정 전략 지표가 포함된 차트 생성"""
    try:
        # 1. 키움 API에서 데이터 가져오기
        chart_data = await kiwoom_api.get_stock_chart_data(stock_code, "1D")
        
        if not chart_data:
            raise HTTPException(status_code=404, detail="차트 데이터가 없습니다")
        
        # 2. DataFrame으로 변환
        df = pd.DataFrame(chart_data)
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df.set_index('timestamp', inplace=True)
        df = df.sort_index()
        
        # 3. 기간에 따른 데이터 필터링
        if period == "1Y":
            df = df.tail(250)
        elif period == "1M":
            df = df.tail(30)
        elif period == "1W":
            df = df.tail(7)
        else:
            df = df.tail(500)
        
        # 4. 컬럼명 변경
        df = df.rename(columns={
            'open': 'Open',
            'high': 'High', 
            'low': 'Low',
            'close': 'Close',
            'volume': 'Volume'
        })
        
        # 5. 전략별 지표 계산
        added_plots = []
        legend_elements = []
        
        if strategy_type.upper() == "MOMENTUM":
            # 모멘텀 계산 (10일 기준)
            df['momentum'] = df['Close'] - df['Close'].shift(10)
            df['momentum_ma'] = df['momentum'].rolling(window=5).mean()
            
            # 0선 추가
            df['zero_line'] = 0
            
            added_plots = [
                mpf.make_addplot(df['momentum'], color='blue', alpha=0.8, width=2, secondary_y=True),
                mpf.make_addplot(df['momentum_ma'], color='red', alpha=0.8, width=1.5, secondary_y=True),
                mpf.make_addplot(df['zero_line'], color='black', alpha=0.5, width=1, linestyle='--', secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='blue', lw=2, label='모멘텀'),
                mlines.Line2D([0], [0], color='red', lw=1.5, label='모멘텀 이동평균'),
                mlines.Line2D([0], [0], color='black', lw=1, linestyle='--', label='0선')
            ]
            
        elif strategy_type.upper() == "DISPARITY":
            # 이격도 계산 (20일 이동평균 기준)
            df['ma20'] = df['Close'].rolling(window=20).mean()
            df['disparity'] = (df['Close'] / df['ma20']) * 100
            
            added_plots = [
                mpf.make_addplot(df['ma20'], color='orange', alpha=0.8, width=2),
                mpf.make_addplot(df['disparity'], color='purple', alpha=0.8, width=2, secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='orange', lw=2, label='20일 이동평균'),
                mlines.Line2D([0], [0], color='purple', lw=2, label='이격도(%)')
            ]
            
        elif strategy_type.upper() == "BOLLINGER":
            # 볼린저밴드 계산
            bb_indicator = BollingerBands(close=df['Close'], window=20, window_dev=2)
            df['bb_upper'] = bb_indicator.bollinger_hband()
            df['bb_middle'] = bb_indicator.bollinger_mavg()
            df['bb_lower'] = bb_indicator.bollinger_lband()
            
            added_plots = [
                mpf.make_addplot(df['bb_upper'], color='red', alpha=0.7, width=1.5),
                mpf.make_addplot(df['bb_middle'], color='blue', alpha=0.8, width=2),
                mpf.make_addplot(df['bb_lower'], color='red', alpha=0.7, width=1.5)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='red', lw=1.5, alpha=0.7, label='볼린저밴드 상단'),
                mlines.Line2D([0], [0], color='blue', lw=2, alpha=0.8, label='볼린저밴드 중간'),
                mlines.Line2D([0], [0], color='red', lw=1.5, alpha=0.7, label='볼린저밴드 하단')
            ]
            
        elif strategy_type.upper() == "RSI":
            # RSI 계산
            rsi_indicator = RSIIndicator(close=df['Close'], window=14)
            df['rsi'] = rsi_indicator.rsi()
            
            # RSI 기준선 추가
            df['rsi_70'] = 70
            df['rsi_30'] = 30
            df['rsi_50'] = 50
            
            # 가중평균거래량 계산 (RSI 전략용)
            volume_period = 20
            def calculate_weighted_avg_volume(volumes):
                if len(volumes) == volume_period:
                    weights = list(range(1, len(volumes) + 1))
                    return sum(v * w for v, w in zip(volumes, weights)) / sum(weights)
                else:
                    return float('nan')
            
            df['weighted_avg_volume'] = df['Volume'].rolling(window=volume_period).apply(calculate_weighted_avg_volume)
            
            # 거래량 비율 계산
            df['volume_ratio'] = df['Volume'] / df['weighted_avg_volume']
            
            # 거래량 기준선 추가
            df['volume_threshold'] = 1.5  # 1.5배 기준선
            
            added_plots = [
                mpf.make_addplot(df['rsi'], color='purple', alpha=0.8, width=2, secondary_y=True),
                mpf.make_addplot(df['rsi_70'], color='red', alpha=0.5, width=1, linestyle='--', secondary_y=True),
                mpf.make_addplot(df['rsi_30'], color='blue', alpha=0.5, width=1, linestyle='--', secondary_y=True),
                mpf.make_addplot(df['rsi_50'], color='gray', alpha=0.3, width=1, linestyle=':', secondary_y=True),
                mpf.make_addplot(df['volume_ratio'], color='orange', alpha=0.7, width=1, secondary_y=True),
                mpf.make_addplot(df['volume_threshold'], color='red', alpha=0.5, width=1, linestyle='--', secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='purple', lw=2, label='RSI'),
                mlines.Line2D([0], [0], color='red', lw=1, linestyle='--', alpha=0.5, label='과매수(70)'),
                mlines.Line2D([0], [0], color='blue', lw=1, linestyle='--', alpha=0.5, label='과매도(30)'),
                mlines.Line2D([0], [0], color='gray', lw=1, linestyle=':', alpha=0.3, label='중립(50)'),
                mlines.Line2D([0], [0], color='orange', lw=1, label='거래량비율'),
                mlines.Line2D([0], [0], color='red', lw=1, linestyle='--', alpha=0.5, label='거래량기준(1.5배)')
            ]
            
        elif strategy_type.upper() == "CHAIKIN":
            # 차이킨 오실레이터 계산
            df['hlc3'] = (df['High'] + df['Low'] + df['Close']) / 3
            df['clv'] = ((df['Close'] - df['Low']) - (df['High'] - df['Close'])) / (df['High'] - df['Low'])
            df['clv'] = df['clv'].fillna(0)
            df['ad'] = (df['clv'] * df['Volume']).cumsum()
            
            # 차이킨 오실레이터 (3일 MA - 10일 MA)
            df['ad_short_ma'] = df['ad'].rolling(window=3).mean()
            df['ad_long_ma'] = df['ad'].rolling(window=10).mean()
            df['chaikin_oscillator'] = df['ad_short_ma'] - df['ad_long_ma']
            
            # 기준선 추가
            df['zero_line'] = 0
            
            added_plots = [
                mpf.make_addplot(df['chaikin_oscillator'], color='orange', alpha=0.8, width=2, secondary_y=True),
                mpf.make_addplot(df['zero_line'], color='gray', alpha=0.5, width=1, linestyle='--', secondary_y=True)
            ]
            
            legend_elements = [
                mlines.Line2D([0], [0], color='orange', lw=2, label='차이킨 오실레이터'),
                mlines.Line2D([0], [0], color='gray', lw=1, linestyle='--', alpha=0.5, label='기준선(0)')
            ]
        
        else:
            raise HTTPException(status_code=400, detail=f"지원하지 않는 전략 타입입니다: {strategy_type}")
        
        # 6. 색상 설정
        mc = mpf.make_marketcolors(
            up="red",
            down="blue",
            volume="inherit"
        )
        
        # 7. 스타일 설정
        s = mpf.make_mpf_style(
            base_mpf_style="charles",
            marketcolors=mc,
            gridaxis='both',
            y_on_right=True,
            facecolor='white',
            edgecolor='black'
        )
        
        # 8. 차트 생성
        buf = io.BytesIO()
        
        # 전략에 따라 secondary_y 사용 여부 결정
        use_secondary_y = strategy_type.upper() in ["MOMENTUM", "DISPARITY", "RSI", "CHAIKIN"]
        
        fig, axes = mpf.plot(
            data=df,
            type='candle',
            style=s,
            figratio=(18, 10),
            mav=(20, 60),
            volume=True,
            scale_width_adjustment=dict(volume=0.6, candle=1.2),
            addplot=added_plots,
            savefig=dict(fname=buf, format='png', dpi=200, bbox_inches='tight'),
            returnfig=True,
            tight_layout=True
        )
        
        # 9. 범례 추가
        if fig and axes and len(axes) > 0:
            try:
                # 기본 범례 요소 추가
                base_legend_elements = [
                    mlines.Line2D([0], [0], color='blue', lw=1, label='20일 이평선'),
                    mlines.Line2D([0], [0], color='orange', lw=1, label='60일 이평선')
                ]
                
                all_legend_elements = legend_elements + base_legend_elements
                
                axes[0].legend(
                    handles=all_legend_elements,
                    loc='upper left',
                    fontsize=10,
                    frameon=True,
                    fancybox=True,
                    shadow=True,
                    ncol=2,
                    bbox_to_anchor=(0, 1)
                )
            except Exception as e:
                logger.warning(f"범례 추가 실패: {e}")
        
        # 10. 이미지 반환
        buf.seek(0)
        image_data = buf.getvalue()
        buf.close()
        
        # Base64 인코딩
        image_base64 = base64.b64encode(image_data).decode('utf-8')
        
        return {
            "image": f"data:image/png;base64,{image_base64}",
            "strategy_type": strategy_type.upper(),
            "stock_code": stock_code,
            "period": period
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"전략 차트 생성 오류: {e}")
        raise HTTPException(status_code=500, detail="전략 차트 생성 중 오류가 발생했습니다.")

@router.get("/chart/strategy/{stock_code}")
async def get_all_strategies_chart(stock_code: str, period: str = "1M"):
    """모든 전략 지표가 포함된 종합 차트 생성"""
    try:
        # 1. 키움 API에서 데이터 가져오기
        chart_data = await kiwoom_api.get_stock_chart_data(stock_code, "1D")
        
        if not chart_data:
            raise HTTPException(status_code=404, detail="차트 데이터가 없습니다")
        
        # 2. DataFrame으로 변환
        df = pd.DataFrame(chart_data)
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df.set_index('timestamp', inplace=True)
        df = df.sort_index()
        
        # 3. 기간에 따른 데이터 필터링
        if period == "1Y":
            df = df.tail(250)
        elif period == "1M":
            df = df.tail(30)
        elif period == "1W":
            df = df.tail(7)
        else:
            df = df.tail(500)
        
        # 4. 컬럼명 변경
        df = df.rename(columns={
            'open': 'Open',
            'high': 'High', 
            'low': 'Low',
            'close': 'Close',
            'volume': 'Volume'
        })
        
        # 5. 모든 전략 지표 계산
        # 모멘텀
        df['momentum'] = df['Close'] - df['Close'].shift(10)
        
        # 이격도
        df['ma20'] = df['Close'].rolling(window=20).mean()
        df['disparity'] = (df['Close'] / df['ma20']) * 100
        
        # 볼린저밴드
        bb_indicator = BollingerBands(close=df['Close'], window=20, window_dev=2)
        df['bb_upper'] = bb_indicator.bollinger_hband()
        df['bb_middle'] = bb_indicator.bollinger_mavg()
        df['bb_lower'] = bb_indicator.bollinger_lband()
        
        # RSI
        rsi_indicator = RSIIndicator(close=df['Close'], window=14)
        df['rsi'] = rsi_indicator.rsi()
        
        # 차이킨 오실레이터
        df['hlc3'] = (df['High'] + df['Low'] + df['Close']) / 3
        df['clv'] = ((df['Close'] - df['Low']) - (df['High'] - df['Close'])) / (df['High'] - df['Low'])
        df['clv'] = df['clv'].fillna(0)
        df['ad'] = (df['clv'] * df['Volume']).cumsum()
        df['ad_short_ma'] = df['ad'].rolling(window=3).mean()
        df['ad_long_ma'] = df['ad'].rolling(window=10).mean()
        df['chaikin_oscillator'] = df['ad_short_ma'] - df['ad_long_ma']
        
        # 6. 차트 플롯 설정
        added_plots = [
            # 볼린저밴드
            mpf.make_addplot(df['bb_upper'], color='red', alpha=0.5, width=1),
            mpf.make_addplot(df['bb_middle'], color='blue', alpha=0.7, width=1.5),
            mpf.make_addplot(df['bb_lower'], color='red', alpha=0.5, width=1),
            # 이동평균
            mpf.make_addplot(df['ma20'], color='orange', alpha=0.8, width=2),
        ]
        
        # 7. 색상 설정
        mc = mpf.make_marketcolors(
            up="red",
            down="blue",
            volume="inherit"
        )
        
        # 8. 스타일 설정
        s = mpf.make_mpf_style(
            base_mpf_style="charles",
            marketcolors=mc,
            gridaxis='both',
            y_on_right=True,
            facecolor='white',
            edgecolor='black'
        )
        
        # 9. 차트 생성
        buf = io.BytesIO()
        fig, axes = mpf.plot(
            data=df,
            type='candle',
            style=s,
            figratio=(18, 10),
            mav=(20, 60),
            volume=True,
            scale_width_adjustment=dict(volume=0.6, candle=1.2),
            addplot=added_plots,
            savefig=dict(fname=buf, format='png', dpi=200, bbox_inches='tight'),
            returnfig=True,
            tight_layout=True
        )
        
        # 10. 범례 추가
        if fig and axes and len(axes) > 0:
            try:
                legend_elements = [
                    mlines.Line2D([0], [0], color='red', lw=1, alpha=0.5, label='볼린저밴드 상/하단'),
                    mlines.Line2D([0], [0], color='blue', lw=1.5, alpha=0.7, label='볼린저밴드 중간'),
                    mlines.Line2D([0], [0], color='orange', lw=2, alpha=0.8, label='20일 이동평균'),
                    mlines.Line2D([0], [0], color='blue', lw=1, label='20일 이평선'),
                    mlines.Line2D([0], [0], color='orange', lw=1, label='60일 이평선')
                ]
                
                axes[0].legend(
                    handles=legend_elements,
                    loc='upper left',
                    fontsize=10,
                    frameon=True,
                    fancybox=True,
                    shadow=True,
                    ncol=2,
                    bbox_to_anchor=(0, 1)
                )
            except Exception as e:
                logger.warning(f"범례 추가 실패: {e}")
        
        # 11. 이미지 반환
        buf.seek(0)
        image_data = buf.getvalue()
        buf.close()
        
        # Base64 인코딩
        image_base64 = base64.b64encode(image_data).decode('utf-8')
        
        return {
            "image": f"data:image/png;base64,{image_base64}",
            "stock_code": stock_code,
            "period": period,
            "strategies": ["MOMENTUM", "DISPARITY", "BOLLINGER", "RSI", "CHAIKIN"]
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"종합 전략 차트 생성 오류: {e}")
        raise HTTPException(status_code=500, detail="종합 전략 차트 생성 중 오류가 발생했습니다.")


# ===== 손절/익절 모니터링 API =====
