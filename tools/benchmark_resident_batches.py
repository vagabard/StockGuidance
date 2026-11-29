"""Synthetic loader comparison; no database access, model fitting, or artifacts."""
import argparse
from datetime import date,timedelta
import json
from time import perf_counter

import numpy as np
import torch

from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.source import SourceIdentity,PriceAdjustment
from stockguidance.datasets.prepared import PreparedHistory
from stockguidance.features.specification import FeatureSpecV2
from stockguidance.targets.specification import TargetSpecV2,TargetKind
from stockguidance.training.batches import make_loader
from stockguidance.training.configuration import BatchStorage,DeviceChoice,TrainingConfig
from stockguidance.training.resident import prepare_batch_sources


def main() -> None:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--tickers",type=int,default=8241)
	parser.add_argument("--cases",type=int,default=252)
	parser.add_argument("--lookback",type=int,default=20)
	parser.add_argument("--batch-size",type=int,default=256)
	parser.add_argument("--repeats",type=int,default=5)
	args = parser.parse_args()
	if min(args.tickers,args.cases,args.lookback,args.batch_size,args.repeats) < 1:
		parser.error("Sizes and repeats must be positive")
	if not torch.cuda.is_available():
		parser.error("CUDA is required")
	start = date(2024,1,2)
	warmup = args.lookback+20
	length = warmup+args.cases+2
	calendar = ExchangeCalendar("XNYS",start-timedelta(days=30),start+timedelta(days=length*3+30))
	sessions = calendar.sessions(start,calendar.end)[:length]
	rng = np.random.default_rng(17)
	closes = np.exp(np.cumsum(rng.normal(0,.005,(length,args.tickers)),axis=0))+10
	features = FeatureSpecV2(tuple(range(1,args.tickers+1)),args.lookback,("price_delta_zscore_20",),adjustment=PriceAdjustment.UNADJUSTED)
	history = PreparedHistory(SourceIdentity("fixture","daily","us","all",PriceAdjustment.UNADJUSTED),calendar,sessions,features,
		TargetSpecV2(kind=TargetKind.RETURN_ZSCORE_PER_TICKER,rolling_window_sessions=20),
		{"close":closes,"price_delta_zscore_20":rng.normal(size=(length,args.tickers))},
		np.zeros((length,args.tickers),dtype=np.uint16),{}, {})
	decisions = tuple(DecisionTiming(sessions[i-1],sessions[i],sessions[i+1],sessions[i].closes_at-timedelta(minutes=30)) for i in range(warmup,warmup+args.cases))
	dataset = history.dataset(decisions,sessions[-1].closes_at)
	config = TrainingConfig(device=DeviceChoice.CUDA,batch_storage=BatchStorage.GPU,batch_size=args.batch_size)
	stream = make_loader(dataset,config,torch.Generator().manual_seed(0),shuffle=False)
	torch.cuda.synchronize()
	started = perf_counter()
	for _ in range(args.repeats):
		for x,y in stream:
			x,y = x.to("cuda"),y.to("cuda")
		torch.cuda.synchronize()
	stream_seconds = (perf_counter()-started)/args.repeats
	sources,report = prepare_batch_sources((dataset,),config,torch.device("cuda"))
	loaded = sources[0].loader(torch.Generator().manual_seed(0),shuffle=False)
	started = perf_counter()
	for _ in range(args.repeats):
		for x,y in loaded:
			x,y = x.to("cuda"),y.to("cuda")
		torch.cuda.synchronize()
	resident_seconds = (perf_counter()-started)/args.repeats
	for expected,actual in zip(stream,loaded,strict=True):
		assert all(torch.equal(a.to("cuda"),b) for a,b in zip(expected,actual))
	print(json.dumps({"scope":"synthetic batch loading only; excludes model fitting","tickers":args.tickers,"cases":args.cases,"lookback":args.lookback,
		"stream_seconds_per_epoch":stream_seconds,"resident_seconds_per_epoch":resident_seconds,
		"resident_preparation":report,"exact_float32_parity":True},sort_keys=True,allow_nan=False))


if __name__ == "__main__":
	main()
