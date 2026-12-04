from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from support.ingestion import FakeDatabase
from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.source import SourceConfig, SourceIdentity, PriceAdjustment
from stockguidance.database.prepared_history import load_prepared_history, PreparationRequired
from stockguidance.database.simplified_schema import initialize_simplified_schema
from stockguidance.features.specification import FeatureSpec, FeatureSpecV2, PriceZScore
from stockguidance.targets.specification import TargetSpec, TargetSpecV2, TargetKind
from stockguidance.preprocessing import PreprocessingSpec, fit_training_preprocessing, fit_preprocessing
from stockguidance.universe.endpoints import EndpointSelection


@pytest.fixture
def fitted_models(monkeypatch):
	from stockguidance.simulation import score_source
	train = score_source.train_from_history
	models = {}
	def capture(request, *args):
		result = train(request, *args)
		if result.resident_model is not None:
			models[result.artifact.artifact_id] = result.resident_model
		return result
	monkeypatch.setattr(score_source, "train_from_history", capture)
	return models


@pytest.fixture
def prepared_store(tmp_path):
	source = SourceConfig(SourceIdentity("fixture", "daily", "us", "all", PriceAdjustment.UNADJUSTED), tmp_path/"data", tmp_path/"db.id")
	db = FakeDatabase(tmp_path/"prepared.sqlite")
	initialize_simplified_schema(source, db, windows=(2,))
	calendar = ExchangeCalendar("XNYS", date(2024,1,1), date(2024,12,31))
	sessions = calendar.sessions(date(2024,7,1), date(2024,7,12))
	for s in sessions:
		db.sql("INSERT INTO transaction_dates (id,transaction_date,raw_complete,raw_revision) VALUES (?,?,1,?)", (s.sequence,str(s.session_date),"a"*64))
	for t in (3,17,29):
		db.sql("INSERT INTO ticker_symbol (id,label) VALUES (?,?)",(t,f"T{t}"))
		for i,s in enumerate(sessions):
			db.sql("INSERT INTO raw_stock_data (ticker_id,date_id,open,close,volume,transactions,state_id) VALUES (?,?,?,?,?,?,1)",(t,s.sequence,10+t+i,10+t+i*i,100+t,20+t))
	decisions = tuple(DecisionTiming(calendar.shift(s,-1),s,calendar.shift(s,1),s.closes_at-timedelta(minutes=30)) for s in sessions[3:6])
	features = FeatureSpec((17,3,29),2,adjustment=PriceAdjustment.UNADJUSTED)
	db.statements.clear()
	return source,db,calendar,sessions,decisions,features


def load(store, **kwargs):
	source,db,calendar,sessions,decisions,features = store
	return load_prepared_history(source,db,calendar,decisions,features,TargetSpec(),**kwargs)


def test_select_then_stream_is_read_only_and_batches_do_not_change_values(prepared_store):
	a = load(prepared_store,batch_size=1,fetch_size=2)
	b = load(prepared_store,batch_size=1000)
	assert a.features.ticker_ids == (17,3,29)
	assert getattr(a,"revision") == getattr(b,"revision")
	np.testing.assert_array_equal(a.fields["close"],b.fields["close"])
	assert not a.fields["close"].flags.writeable
	assert a.timings["array_bytes"] == sum(x.nbytes for x in a.fields.values()) + a.quality.nbytes
	assert all(sql.lstrip().split()[0] in {"SELECT","START"} for sql,_ in prepared_store[1].statements)
	assert not any("observed_at" in sql or "available_at" in sql or "recorded_at" in sql or "completed_at" in sql for sql,_ in prepared_store[1].statements)
	assert len([q for q in a.timings["queries"] if "load batch" in q["name"]]) == 3
	assert len([q for q in b.timings["queries"] if "load batch" in q["name"]]) == 1


def test_simulation_spy_comparison_loads_only_evaluation_closes_outside_model_universe(prepared_store,tmp_path,monkeypatch,capsys):
	import json
	from stockguidance.cli import simulate as cli
	from stockguidance.database.table_names import load_table_names
	from stockguidance.workflows import flexible_recommendation, flexible_simulation, simulation_runtime
	source,db,calendar,sessions,decisions,features = prepared_store
	source.database_config.write_text(json.dumps({"host":"fixture","database":"fixture","user":"fixture","password":""}),encoding="utf-8")
	for module in (flexible_recommendation,flexible_simulation,simulation_runtime):
		monkeypatch.setattr(module,"source_from_database",lambda *args:(source,load_table_names()))
		monkeypatch.setattr(module,"MySQLConnectionFactory",lambda:db)
	db.sql("INSERT INTO ticker_symbol (id,label) VALUES (?,?)",(99,"SPY"))
	# No training/warmup observations exist for SPY: it is a benchmark only.
	for session,price in zip(sessions[-5:],(100,110,120,90,150),strict=True):
		db.sql("INSERT INTO raw_stock_data (ticker_id,date_id,open,close,volume,transactions,state_id) VALUES (?,?,?,?,?,?,1)",(99,session.sequence,price,price,100,100))
	config = tmp_path / "configuration.json"
	config.write_text(json.dumps({"features":{"lookback_sessions":1},"tickers":["T3","T17"],"training":{"epochs":1,"device":"cpu"},"model":{"hidden_widths":[]}}),encoding="utf-8")
	db.statements.clear()
	assert cli.main(["--config",str(config),"--start-date","2024-07-02","--end-date","2024-07-07","--simulation-period","5d","--top-k","1","--runs-root",str(tmp_path / "runs")]) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["features"]["ticker_ids"] == [3,17]
	assert report["spy_comparison"]["complete"]
	assert report["spy_comparison"]["ticker_id"] == 99
	assert report["spy_comparison"]["buy_and_hold"]["final_equity"] == "1500.00"
	assert len(report["spy_comparison"]["execution_evidence"]) == 5
	assert all(sql.lstrip().split()[0] in {"SELECT","START"} for sql,_ in db.statements)


@pytest.mark.parametrize("problem",["missing","invalid","unprepared"])
def test_spy_loader_marks_missing_or_unprepared_data_unavailable(prepared_store,problem):
	from stockguidance.database.spy_prices import load_spy_prices
	from stockguidance.database.table_names import load_table_names
	from stockguidance.market_data.history import HistoryBoundary,HistoryProvenance
	source,db,calendar,sessions,decisions,features = prepared_store
	history = load(prepared_store)
	db.sql("INSERT INTO ticker_symbol (id,label) VALUES (?,?)",(99,"SPY"))
	for session in sessions:
		db.sql("INSERT INTO raw_stock_data (ticker_id,date_id,open,close,volume,transactions,state_id) VALUES (?,?,?,?,?,?,1)",(99,session.sequence,100,100,100,100))
	if problem == "missing": db.sql("DELETE FROM raw_stock_data WHERE ticker_id=99 AND date_id=?",(sessions[4].sequence,))
	elif problem == "invalid": db.sql("UPDATE raw_stock_data SET state_id=2 WHERE ticker_id=99 AND date_id=?",(sessions[4].sequence,))
	else: db.sql("UPDATE transaction_dates SET raw_complete=0 WHERE id=?",(sessions[4].sequence,))
	cutoff = sessions[-1].closes_at
	boundary = HistoryBoundary(source.identity,calendar.calendar_id,sessions[0].session_date,HistoryProvenance.EXPLICIT_BOUNDARY,"fixture",cutoff)
	prices = load_spy_prices(source,db,load_table_names(),boundary,calendar,sessions[3].session_date,sessions[-1].session_date,cutoff,history=history)
	assert prices.ticker_id == 99 and prices.reason is None
	frame = next(frame for frame in prices.frames if frame.session == sessions[4])
	assert not frame.quotes and frame.issues


def test_spy_loader_reuses_prepared_history_without_database_reads(prepared_store):
	from stockguidance.database.spy_prices import load_spy_prices
	from stockguidance.database.table_names import load_table_names
	from stockguidance.market_data.history import HistoryBoundary,HistoryProvenance
	source,db,calendar,sessions,decisions,features = prepared_store
	db.sql("UPDATE ticker_symbol SET label='SPY' WHERE id=17")
	history = load(prepared_store,extra_sessions=sessions)
	cutoff = sessions[-1].closes_at
	boundary = HistoryBoundary(source.identity,calendar.calendar_id,sessions[0].session_date,HistoryProvenance.EXPLICIT_BOUNDARY,"fixture",cutoff)
	db.statements.clear()
	prices = load_spy_prices(source,db,load_table_names(),boundary,calendar,sessions[3].session_date,sessions[-1].session_date,cutoff,history=history)
	assert prices.ticker_id == 17 and len(prices.frames) == len(sessions[3:])
	assert not db.statements


def test_gaps_in_warmup_simulation_or_labels_exclude_ticker_and_repairs_count(prepared_store):
	source,db,calendar,sessions,decisions,features = prepared_store
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=29 AND date_id=?",(sessions[1].sequence,))
	db.sql("UPDATE raw_stock_data SET state_id=4 WHERE ticker_id=3 AND date_id=?",(sessions[2].sequence,))
	history = load(prepared_store)
	assert history.features.ticker_ids == (17,3)
	assert history.selection["exclusions"]["close"] == [29]
	assert history.quality.any()
	assert history.sample(decisions[0]).features.quality


def test_missing_global_preparation_fails_without_fetching_provider(prepared_store):
	prepared_store[1].sql("UPDATE transaction_dates SET raw_complete=0")
	with pytest.raises(PreparationRequired,match="update_market_data"):
		load(prepared_store)


@pytest.mark.parametrize("problem", ["missing session rows", "raw_complete=0", "missing raw_revision"])
def test_incomplete_session_error_identifies_dates_and_required_range(prepared_store, problem):
	_,db,_,sessions,_,_ = prepared_store
	day = sessions[2]
	if problem == "missing session rows":
		db.sql("DELETE FROM transaction_dates WHERE id=?", (day.sequence,))
	elif problem == "raw_complete=0":
		db.sql("UPDATE transaction_dates SET raw_complete=0 WHERE id=?", (day.sequence,))
	else:
		db.sql("UPDATE transaction_dates SET raw_revision=NULL WHERE id=?", (day.sequence,))
	db.statements.clear()
	with pytest.raises(PreparationRequired) as error:
		load(prepared_store)
	message = str(error.value)
	assert f"required range {sessions[1].session_date} through {sessions[6].session_date} (including warmup)" in message
	assert f"{problem}: 1 sessions [{day.session_date}]" in message
	assert "update_market_data" in message
	assert all(sql.lstrip().split()[0] in {"SELECT","START"} for sql,_ in db.statements)
	assert not any("load batch" in sql or sql.startswith("SELECT date_id,ticker_id,close,") for sql,_ in db.statements)


def test_windows_and_targets_match_manual_layout_and_use_no_later_features(prepared_store):
	history = load(prepared_store)
	decisions = prepared_store[4]
	for d in decisions:
		end = history.position(d.previous_session)+1
		closes = history.fields["close"][end-2:end]
		np.testing.assert_allclose(history.feature_array(d), (closes/closes[0]-1).reshape(-1))
		raw,transformed = history.target_arrays(d)
		np.testing.assert_allclose(raw,history.fields["close"][end+1]/history.fields["close"][end]-1)
		np.testing.assert_array_equal(raw,transformed)
	assert history.dataset(decisions,decisions[-1].decision_cutoff).excluded[-1].target_state.value == "not_yet_available"


@pytest.mark.parametrize("method",["none","standard","min_max"])
def test_streamed_preprocessing_matches_materialized_reference(prepared_store,method):
	history = load(prepared_store)
	dataset = history.dataset(prepared_store[4],history.sessions[-1].closes_at)
	x,y = zip(*(dataset.case_arrays(i) for i in range(len(dataset.eligible))))
	spec = PreprocessingSpec(method,method)
	actual = fit_training_preprocessing(dataset,spec)
	expected = fit_preprocessing(spec,np.asarray(x),np.asarray(y),feature_specification=history.features,target_specification=history.target,data_revision=dataset.revision)
	np.testing.assert_allclose(actual.input.location,expected.input.location,atol=1e-14)
	np.testing.assert_allclose(actual.input.scale,expected.input.scale,atol=1e-14)
	np.testing.assert_allclose(actual.output.scale,expected.output.scale,atol=1e-14)


def test_budget_fails_before_allocation(prepared_store):
	with pytest.raises(MemoryError,match="budget"):
		load(prepared_store,max_array_bytes=1)


def test_array_dataset_trains_exports_and_reloads(prepared_store,tmp_path):
	from stockguidance.training.configuration import TrainingConfig, DeviceChoice
	from stockguidance.workflows.train_model import HistoryTrainingRequest, train_from_history
	from stockguidance.market_data.history import HistoryBoundary, HistoryProvenance
	from stockguidance.market_data.publication import DailyPublicationPolicy
	from stockguidance.market_data.availability import AvailabilityPolicy
	from stockguidance.artifacts.loading import load_artifact
	history = load(prepared_store)
	cutoff = history.sessions[-1].closes_at
	boundary = HistoryBoundary(history.source,history.calendar.calendar_id,history.sessions[0].session_date,HistoryProvenance.EXPLICIT_BOUNDARY,"fixture",cutoff)
	request = HistoryTrainingRequest(prepared_store[4],cutoff,history.features,history.target,TrainingConfig(epochs=1,device=DeviceChoice.CPU),tmp_path/"model.sgmodel",availability_policy=AvailabilityPolicy.CURRENT_PREPARED)
	result = train_from_history(request,boundary,history.calendar,DailyPublicationPolicy(timedelta(0),"fixture"),history)
	assert result.training_samples == 3
	assert load_artifact(result.artifact).metadata.semantics.availability_policy is AvailabilityPolicy.CURRENT_PREPARED
	assert (tmp_path/"model.data.json").is_file()


def seed_zscores(store):
	from stockguidance.market_data.identity import source_key
	from stockguidance.zscores.storage import ZScoreSeriesDefinition
	from stockguidance.zscores.specification import ZScoreFamily, CALCULATION_VERSION, FLOAT32_PRECISION
	from stockguidance.database.table_names import load_table_names
	source,db,calendar,sessions,_,_ = store
	definition = ZScoreSeriesDefinition(source_key(source.identity),calendar.calendar_id,ZScoreFamily.PRICE,2,CALCULATION_VERSION,FLOAT32_PRECISION,"not_applicable")
	values = definition.as_payload()
	columns = tuple(values)
	db.sql(f"INSERT INTO stockguidance_zscore_series (series_key,{','.join('`'+c+'`' for c in columns)},created_at) VALUES ({','.join('?' for _ in range(len(columns)+2))})",(definition.series_key,*values.values(),"2026-01-01"))
	table = load_table_names().resolve_zscore_tables((2,))[2].price
	for i,s in enumerate(sessions):
		# Late preparation and actual receipt availability are deliberately irrelevant.
		db.sql("INSERT INTO stockguidance_zscore_sessions (series_key,date_id,dependency_digest,availability_digest,actual_input_available,completed_at,row_count,ready_count,status_counts,content_digest) VALUES (?,?,'x','x',0,'2026-01-01',3,3,'{}','x')",(definition.series_key,s.sequence))
		for t in (3,17,29):
			db.sql(f"INSERT INTO {table} (date_id,ticker_id,zscore,status,quality_flags,gap_length,provenance) VALUES (?,?,?,0,0,0,'[]')",(s.sequence,t,float(i+t)))
	return table


def test_selected_channels_require_ready_values_and_completion_but_ignore_receipts(prepared_store):
	source,db,calendar,sessions,decisions,features = prepared_store
	table = seed_zscores(prepared_store)
	features = FeatureSpecV2(features.ticker_ids,2,(PriceZScore(2),"raw_volume"),adjustment=features.adjustment)
	db.sql(f"UPDATE {table} SET status=2,zscore=NULL WHERE ticker_id=29 AND date_id=?",(sessions[2].sequence,))
	history = load_prepared_history(source,db,calendar,decisions,features,TargetSpec())
	assert history.features.ticker_ids == (17,3)
	window = history.feature_array(decisions[0]).reshape(2,2,2)
	np.testing.assert_array_equal(window[:,:,1],[[117,103],[117,103]])
	assert history.selection["exclusions"]["price_zscore_2"] == [29]
	db.sql("DELETE FROM stockguidance_zscore_sessions WHERE date_id=?",(sessions[2].sequence,))
	with pytest.raises(PreparationRequired,match="price_zscore_2") as error:
		load_prepared_history(source,db,calendar,decisions,features,TargetSpec())
	assert "1 of 4 required sessions" in str(error.value)
	assert f"missing completion metadata: [{sessions[2].session_date}]" in str(error.value)


@pytest.mark.parametrize("kind",[TargetKind.RETURN_ZSCORE_PER_TICKER,TargetKind.RETURN_ZSCORE_CROSS_SECTIONAL])
def test_array_targets_match_existing_formulas(prepared_store,kind):
	from stockguidance.database.repositories.closes import CloseQuery
	from stockguidance.database.repositories.sessions import SessionQuery
	from stockguidance.market_data.history import HistoryBoundary,HistoryProvenance
	from stockguidance.targets.construction import construct_targets
	source,db,calendar,sessions,decisions,features = prepared_store
	if kind is TargetKind.RETURN_ZSCORE_PER_TICKER:
		warmup = calendar.sessions(calendar.shift(decisions[0].entry_session,-20).session_date,calendar.shift(sessions[0],-1).session_date)
		for i,s in enumerate(warmup):
			db.sql("INSERT INTO transaction_dates (id,transaction_date,raw_complete,raw_revision) VALUES (?,?,1,?)",(s.sequence,str(s.session_date),"a"*64))
			for t in features.ticker_ids:
				db.sql("INSERT INTO raw_stock_data (ticker_id,date_id,close,state_id) VALUES (?,?,?,1)",(t,s.sequence,10+t+i))
	target = TargetSpecV2(kind=kind,rolling_window_sessions=20 if kind is TargetKind.RETURN_ZSCORE_PER_TICKER else None)
	history = load_prepared_history(source,db,calendar,decisions,features,target)
	cutoff = sessions[-1].closes_at
	boundary = HistoryBoundary(source.identity,calendar.calendar_id,history.sessions[0].session_date,HistoryProvenance.EXPLICIT_BOUNDARY,"fixture",cutoff)
	data = history.read(CloseQuery(SessionQuery(boundary,history.sessions,cutoff),features.ticker_ids))
	for d in decisions:
		expected = construct_targets(target,features.ticker_ids,d.entry_session,d.exit_session,data)
		raw,transformed = history.target_arrays(d)
		np.testing.assert_allclose(raw,expected.raw)
		np.testing.assert_allclose(transformed,expected.transformed,atol=1e-14)


def test_default_batch_boundary_1001_tickers(prepared_store):
	import sqlite3
	source,db,calendar,sessions,decisions,features = prepared_store
	with sqlite3.connect(db.path) as connection:
		connection.executemany("INSERT INTO ticker_symbol (id,label) VALUES (?,?)",((t,f"T{t}") for t in range(100,1098)))
		connection.executemany("INSERT INTO raw_stock_data (ticker_id,date_id,close,state_id) VALUES (?,?,10,1)",((t,s.sequence) for t in range(100,1098) for s in sessions))
	history = load_prepared_history(source,db,calendar,decisions,features,TargetSpec(),selection=EndpointSelection())
	assert len(history.features.ticker_ids)==1001
	assert len([q for q in history.timings["queries"] if "close load batch" in q["name"]])==2


@pytest.mark.parametrize("resident", [False, True])
def test_target_simulation_reuses_bulk_history_and_never_updates(prepared_store,tmp_path,monkeypatch,resident):
	from decimal import Decimal
	from stockguidance.database.table_names import load_table_names
	from stockguidance.market_data.publication import DailyPublicationPolicy
	from stockguidance.portfolio.policy import AllocationPolicy
	from stockguidance.portfolio.precision import ExecutionPolicy
	from stockguidance.recommendations.eligibility import EligibilityPolicy
	from stockguidance.simulation.jobs import SimulationConfiguration,WalkForwardConfiguration
	from stockguidance.simulation.configuration import EvaluationPolicy
	from stockguidance.simulation.options import SimulationOptions
	from stockguidance.training.configuration import TrainingConfig,DeviceChoice
	from stockguidance.training.session import TrainingSession
	from stockguidance.workflows import simulation_runtime as module
	source,db,calendar,sessions,decisions,features = prepared_store
	monkeypatch.setattr(module,"source_from_database",lambda *args:(source,load_table_names()))
	configuration = SimulationConfiguration(source,features,sessions[5].session_date,sessions[7].session_date,AllocationPolicy.ALTERNATE_SESSIONS,sessions[5].session_date,Decimal("1000.00"),timedelta(minutes=30),DailyPublicationPolicy(timedelta(0),"fixture"),sessions[-1].closes_at,EligibilityPolicy(0),1,ExecutionPolicy(),WalkForwardConfiguration(sessions[3].session_date,sessions[3].session_date,timedelta(minutes=30),TrainingConfig(epochs=1,device=DeviceChoice.CPU),1))
	session = TrainingSession() if resident else None
	options = SimulationOptions(EvaluationPolicy.TRAIN_THEN_SIMULATE,artifacts_directory=tmp_path/"models",session=session)
	result = module._target_simulation(configuration,options,db,load_table_names())
	assert result.successful
	assert result.forecasts and result.training_runs
	assert result.data_preparation["selection"]["ticker_ids"] == [17,3,29]
	assert all(sql.lstrip().split()[0] in {"SELECT","START"} for sql,_ in db.statements)
	assert len([sql for sql,_ in db.statements if sql.startswith("SELECT date_id,ticker_id,close,")]) == 1
	if session is not None:
		context = session.simulation_context
		model = session.state["model"]
		queries = len(db.statements)
		for name in ("ExchangeCalendar", "required_session_scope", "load_prepared_history", "load_spy_prices"):
			monkeypatch.setattr(module, name, lambda *args, **kwargs: pytest.fail("Epoch stop repeated simulation preparation"))
		session.expected_epoch = 1
		continued = replace(configuration, retraining=replace(configuration.retraining,
			configuration=replace(configuration.retraining.configuration, epochs=2)))
		second = module._target_simulation(continued, options, db, load_table_names())
		assert second.successful and second.training_runs[0][1].completed_epochs == 2
		assert session.state["model"] is model and session.simulation_context is context
		assert len(db.statements) == queries
		with pytest.raises(ValueError, match="settings changed"):
			module._target_simulation(replace(continued, top_k=2), options, db, load_table_names())


def test_flexible_train_and_existing_model_simulations_use_database_selection(prepared_store, tmp_path, monkeypatch, capsys, fitted_models):
	import json
	from stockguidance.cli import simulate as cli
	from stockguidance.database.table_names import load_table_names
	from stockguidance.workflows import flexible_recommendation, flexible_simulation, simulation_runtime
	source, db, calendar, sessions, decisions, features = prepared_store
	source.database_config.write_text(json.dumps({"host": "fixture", "database": "fixture", "user": "fixture", "password": ""}), encoding="utf-8")
	for module in (flexible_recommendation, flexible_simulation, simulation_runtime):
		monkeypatch.setattr(module, "source_from_database", lambda *args: (source, load_table_names()))
		monkeypatch.setattr(module, "MySQLConnectionFactory", lambda: db)
	settings = tmp_path / "settings.json"
	settings.write_text(json.dumps({"features": {"lookback_sessions": 1}, "training": {"epochs": 1, "device": "cpu"}, "model": {"hidden_widths": []}}), encoding="utf-8")
	common = ["--runs-root", str(tmp_path / "saved"), "--top-k", "1"]
	assert cli.main(["--config", str(settings), "--start-date", "2024-07-02", "--end-date", "2024-07-07", "--simulation-period", "5d", *common]) == 0
	fresh = json.loads(capsys.readouterr().out)
	assert fresh["features"]["ticker_ids"] == [3,17,29]
	assert len(fresh["training_runs"]) == 1
	assert [r["session"] for r in fresh["equity"]] == [f"2024-07-{d:02}" for d in (8,9,10,11,12)]
	assert not list((tmp_path / "saved").rglob("*.sgmodel"))
	from stockguidance.artifacts.exporting import export_artifact
	model = next(iter(fitted_models.values()))
	artifact = tmp_path / "standalone.sgmodel"
	export_artifact(artifact, model.model, model.metadata)
	# Training ends Friday July 5; omitting the start resumes Monday July 8.
	assert cli.main(["--artifact", str(artifact), "--simulation-period", "5d", *common]) == 0
	fixed = json.loads(capsys.readouterr().out)
	assert not fixed["training_runs"]
	assert fixed["equity"] == fresh["equity"]
	assert all(sql.lstrip().split()[0] in {"SELECT", "START"} for sql,_ in db.statements)
	# Missing future data cannot change the fitted model's output mapping.
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=29 AND date_id=?", (sessions[-1].sequence,))
	assert cli.main(["--artifact", str(artifact), "--simulation-start-date", "2024-07-08", "--simulation-period", "5d", *common]) in (0, 2)
	missing = json.loads(capsys.readouterr().out)
	assert missing["successful"] and missing["features"]["ticker_ids"] == [3,17,29]
	assert missing["execution_evidence"][-1]["issues"] == [{"ticker_id": 29, "state": "missing"}]
	assert missing["data_preparation"]["selection"]["coverage_gaps"]["close"] == [29]


def test_independent_sweep_fits_every_date_range_and_architecture(prepared_store, tmp_path, monkeypatch, fitted_models):
	import json
	from pathlib import Path
	from stockguidance.artifacts.loading import load_artifact
	from stockguidance.database.table_names import load_table_names
	from stockguidance.workflows import flexible_recommendation, flexible_simulation, simulation_runtime
	from stockguidance.workflows.flexible_simulation import SimulationSetup
	from stockguidance.workflows.simulation_sweep import SweepOptions, run_sweep
	source, db, calendar, sessions, decisions, features = prepared_store
	source.database_config.write_text(json.dumps({"host": "fixture", "database": "fixture", "user": "fixture", "password": ""}), encoding="utf-8")
	for module in (flexible_recommendation, flexible_simulation, simulation_runtime):
		monkeypatch.setattr(module, "source_from_database", lambda *args: (source, load_table_names()))
		monkeypatch.setattr(module, "MySQLConnectionFactory", lambda: db)
	config = tmp_path / "config.json"
	config.write_text(json.dumps({"features": {"lookback_sessions": 1}, "retraining": {"training": {"epochs": 1, "device": "cpu"}, "model": {"hidden_widths": [64,64]}}}), encoding="utf-8")
	plan = run_sweep(SweepOptions(tmp_path / "dates.json", ("3d", "4d"), hidden_layers=((2,), (3,2)),
		simulation=SimulationSetup(config=config, simulation_period=2, top_k=1), date_start="2024-07-08", date_end="2024-07-09", datetrials=2,
		output_directory=tmp_path / "sweep"))
	assert plan["complete"] and plan["total_trials"] == 8
	assert plan["counts"] == {"completed": 4, "failed": 0, "pending": 0, "running": 0}
	from stockguidance.runs import RunDirectoryService, RunOperation
	service = RunDirectoryService(tmp_path)
	trials = [item for item in service.list_runs(include_invalid=False) if item.manifest.operation is RunOperation.TRIAL]
	assert len(trials) == 8
	paths = []
	for trial in trials:
		report = json.loads((trial.path / "reports/simulation.json").read_text())
		assert trial.manifest.resolved_configuration["training_configuration"]["shuffle"] is True
		assert len(report["training_runs"]) == 1 and len(report["equity"]) == 2
		assert report["initial_portfolio"]["initial_capital"] == "1000.00"
		assert not trial.manifest.artifacts
		artifact = report["training_runs"][0]["result"]["artifact"]
		assert artifact["path"] is None and not artifact["persisted"]
		paths.append(artifact["artifact_id"])
		parameters = service.read(trial.manifest.parent_run_id).original_configuration
		assert list(fitted_models[artifact["artifact_id"]].metadata.model.hidden_widths) == parameters["hidden_layers"]
		assert report["start_session"] == ("2024-07-09" if trial.manifest.original_configuration["training_end"] == "2024-07-08" else "2024-07-10")
	assert len(set(paths)) == 8
	assert all(sql.lstrip().split()[0] in {"SELECT", "START"} for sql,_ in db.statements)


def test_sweep_selects_complete_training_and_simulation_universe_before_fitting(prepared_store, tmp_path, monkeypatch, capsys, fitted_models):
	import json
	from pathlib import Path
	from stockguidance.artifacts.loading import load_artifact
	from stockguidance.database.table_names import load_table_names
	from stockguidance.workflows import flexible_recommendation, flexible_simulation, simulation_runtime
	from stockguidance.workflows.flexible_simulation import SimulationSetup
	from stockguidance.workflows.simulation_sweep import SweepOptions, run_sweep
	source, db, calendar, sessions, decisions, features = prepared_store
	source.database_config.write_text(json.dumps({"host": "fixture", "database": "fixture", "user": "fixture", "password": ""}), encoding="utf-8")
	for module in (flexible_recommendation, flexible_simulation, simulation_runtime):
		monkeypatch.setattr(module, "source_from_database", lambda *args: (source, load_table_names()))
		monkeypatch.setattr(module, "MySQLConnectionFactory", lambda: db)
	monkeypatch.setattr(simulation_runtime, "load_prepared_history", lambda *args, **kwargs: pytest.fail("Prepared training/simulation history must be reused"))
	config = tmp_path / "config.json"
	config.write_text(json.dumps({"features": {"lookback_sessions": 1}, "training": {"epochs": 1, "device": "cpu"}}), encoding="utf-8")
	# Training ends July 5. T29 has no row on the first evaluation day,
	# July 8, and T17's July 10 liquidity is unavailable. Both must be
	# removed before fitting, leaving T3 present for every session.
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=29 AND date_id=?", (calendar.session(date(2024,7,8)).sequence,))
	db.sql("UPDATE raw_stock_data SET transactions=NULL WHERE ticker_id=17 AND date_id=?", (calendar.session(date(2024,7,10)).sequence,))
	plan = run_sweep(SweepOptions(tmp_path / "dates.json", ("3d",), hidden_layers=((2,),),
		simulation=SimulationSetup(config=config, simulation_period=5, top_k=1, allocation_policy="staggered_halves"),
		date_start="2024-07-05", date_end="2024-07-05", datetrials=1, output_directory=tmp_path / "sweep"))
	assert plan["complete"]
	trial_path, = (tmp_path / "sweep").glob("*/trial1/reports/simulation.json")
	report = json.loads(trial_path.read_text())
	assert report["successful"] and report["complete"]
	assert len(report["training_runs"]) == 1 and len(report["equity"]) == 5
	assert report["features"]["ticker_ids"] == [3]
	assert not any(e["kind"] == "skipped_decision" for e in report["events"])
	assert all(not frame["issues"] for frame in report["execution_evidence"])
	selection = report["data_preparation"]["selection"]
	assert selection["coverage_scope"] == "training_and_simulation"
	assert selection["exclusions"]["close"] == [29]
	assert selection["exclusions"]["transactions"] == [17]
	model = fitted_models[report["training_runs"][0]["result"]["artifact"]["artifact_id"]]
	assert model.metadata.semantics.features.ticker_ids == (3,)
	assert model.metadata.training.last_exit == date(2024,7,5)
	assert len([sql for sql,_ in db.statements if sql.startswith("SELECT date_id,ticker_id,close,")]) == 1
	assert "1 fit(s)" in capsys.readouterr().err


def test_configured_training_uses_one_load_for_training_holdout_and_predictions(prepared_store,tmp_path):
	from stockguidance.calendar.ranges import DatePlanSpec,ExplicitRange,AbsoluteDate,DependencySpec,SourceCoverageSnapshot
	from stockguidance.features.specification import FeatureChannel
	from stockguidance.training.configured import ConfiguredTrainingJob,execute_configured_training
	from stockguidance.training.configuration import TrainingConfig,DeviceChoice
	from stockguidance.market_data.publication import DailyPublicationPolicy
	from stockguidance.runs.service import RunDirectoryService
	source,db,calendar,sessions,decisions,features = prepared_store
	coverage = SourceCoverageSnapshot.from_verified_dates(source.identity,calendar.calendar_id,"fixture",tuple(s.session_date for s in sessions),snapshot_id="fixture")
	job = ConfiguredTrainingJob(source,DatePlanSpec(ExplicitRange(AbsoluteDate(sessions[3].session_date),AbsoluteDate(sessions[4].session_date)),ExplicitRange(AbsoluteDate(sessions[6].session_date),AbsoluteDate(sessions[7].session_date)),DependencySpec(model_lookback_sessions=2,simulation_horizon_sessions=2)),2,(FeatureChannel.RELATIVE_CLOSE,),TrainingConfig(epochs=1,device=DeviceChoice.CPU),DailyPublicationPolicy(timedelta(0),"fixture"),timedelta(minutes=30))
	result = execute_configured_training(job,coverage=coverage,connect=db,runs=RunDirectoryService(tmp_path/"runs",project=tmp_path))
	assert result.training.training_samples==2
	assert result.training.evaluation_samples==1
	assert result.universe.ordered_ticker_ids==(3,17,29)
	assert len([sql for sql,_ in db.statements if sql.startswith("SELECT date_id,ticker_id,close,")])==1
	assert all(sql.lstrip().split()[0] in {"SELECT","START"} for sql,_ in db.statements)


def test_recommendation_simulation_freezes_stored_channel_universe(prepared_store,tmp_path):
	from decimal import Decimal
	from stockguidance.database.table_names import load_table_names
	from stockguidance.market_data.publication import DailyPublicationPolicy
	from stockguidance.portfolio.policy import AllocationPolicy
	from stockguidance.portfolio.precision import ExecutionPolicy
	from stockguidance.recommendations.eligibility import EligibilityPolicy
	from stockguidance.simulation.jobs import SimulationConfiguration,WalkForwardConfiguration
	from stockguidance.simulation.configuration import EvaluationPolicy
	from stockguidance.simulation.options import SimulationOptions
	from stockguidance.training.configuration import TrainingConfig,DeviceChoice
	from stockguidance.workflows.recommendation_simulation import simulate_recommendations
	source,db,calendar,sessions,decisions,features = prepared_store
	seed_zscores(prepared_store)
	db.statements.clear()
	configuration = SimulationConfiguration(source,features,sessions[5].session_date,sessions[7].session_date,AllocationPolicy.ALTERNATE_SESSIONS,sessions[5].session_date,Decimal("1000.00"),timedelta(minutes=30),DailyPublicationPolicy(timedelta(0),"fixture"),sessions[-1].closes_at,EligibilityPolicy(0),1,ExecutionPolicy(),WalkForwardConfiguration(sessions[3].session_date,sessions[4].session_date,timedelta(minutes=30),TrainingConfig(epochs=1,device=DeviceChoice.CPU),1),recommendation_setup={"tickers":["T17","T3"],"features":{"channels":["price_zscore_2"],"lookback_sessions":2}})
	result = simulate_recommendations(configuration,SimulationOptions(EvaluationPolicy.CHRONOLOGICAL_RETRAIN,artifacts_directory=tmp_path/"models"),source,db,load_table_names())
	assert result.successful
	assert len(result.training_runs)==2
	assert all(f.sample.features.specification.ticker_ids==(17,3) for f in result.forecasts)
	assert all(sql.lstrip().split()[0] in {"SELECT","START"} for sql,_ in db.statements)
	assert len([sql for sql,_ in db.statements if "SELECT date_id,ticker_id,zscore," in sql])==1


def test_recommendation_runtime_uses_preloaded_history_without_provider(prepared_store,tmp_path,monkeypatch):
	from stockguidance.database.table_names import load_table_names
	from stockguidance.market_data.publication import DailyPublicationPolicy
	from stockguidance.market_data.corrections import CorrectionPolicy
	from stockguidance.models.policy import ModelRefreshPolicy
	from stockguidance.portfolio.policy import AllocationPolicy
	from stockguidance.recommendations.eligibility import EligibilityPolicy
	from stockguidance.recommendations.jobs import RecommendationConfiguration,RetrainingConfiguration
	from stockguidance.recommendations.options import RecommendationOptions
	from stockguidance.training.configuration import TrainingConfig,DeviceChoice
	from stockguidance.workflows import recommendation_runtime as module
	source,db,calendar,sessions,decisions,features = prepared_store
	entry = sessions[7]
	inference = DecisionTiming(calendar.shift(entry,-1),entry,calendar.shift(entry,1),entry.closes_at-timedelta(minutes=30))
	history = load_prepared_history(source,db,calendar,(*decisions,inference),features,TargetSpec(),label_decisions=decisions,transaction_sessions=(inference.previous_session,))
	db.statements.clear()
	monkeypatch.setattr(module,"source_from_database",lambda *args:(source,load_table_names()))
	configuration = RecommendationConfiguration(source,history.features,history.sessions[0].session_date,sessions[6].session_date,entry.session_date,AllocationPolicy.ALTERNATE_SESSIONS,entry.session_date,DailyPublicationPolicy(timedelta(0),"fixture"),CorrectionPolicy(timedelta(days=30),timedelta(hours=1),timedelta(days=7),"fixture"),EligibilityPolicy(0),1,RetrainingConfiguration(decisions[0].entry_session.session_date,decisions[-1].entry_session.session_date,timedelta(minutes=30),TrainingConfig(epochs=1,device=DeviceChoice.CPU)),runs_root=tmp_path/"runs",replay_cutoff=inference.decision_cutoff,prepared_history=history)
	result = module._target_assemble(configuration,RecommendationOptions(ModelRefreshPolicy.RETRAIN,tmp_path/"model.sgmodel"),db,load_table_names())
	assert result.training.training_samples==3
	assert result.sample.features.values is not None
	assert not db.statements


@pytest.mark.parametrize("change",["duplicate","missing","unexpected"])
def test_cursor_key_corruption_is_rejected(prepared_store,monkeypatch,change):
	from support.ingestion import FakeCursor
	original = FakeCursor.fetchmany
	changed = False
	def corrupt(cursor,size=8192):
		nonlocal changed
		rows = original(cursor,size)
		if rows and not changed and cursor.database.statements[-1][0].startswith("SELECT date_id,ticker_id,close,"):
			changed=True
			if change=="duplicate":
				return [*rows,rows[0]]
			if change=="missing":
				return rows[1:]
			return [(rows[0][0],999999,rows[0][2],rows[0][3]),*rows[1:]]
		return rows
	monkeypatch.setattr(FakeCursor,"fetchmany",corrupt)
	with pytest.raises(ValueError,match="duplicate|omitted|unexpected"):
		load(prepared_store)


def test_updater_uses_largest_registered_window_for_its_context(prepared_store,monkeypatch):
	from stockguidance.database import simplified_runtime as module
	from stockguidance.zscores.storage import ZScoreSeriesDefinition
	from stockguidance.zscores.specification import ZScoreFamily,CALCULATION_VERSION,FLOAT32_PRECISION
	from stockguidance.market_data.identity import source_key
	source,db,calendar,sessions,decisions,features = prepared_store
	definition = ZScoreSeriesDefinition(source_key(source.identity),calendar.calendar_id,ZScoreFamily.PRICE,20,CALCULATION_VERSION,FLOAT32_PRECISION,"not_applicable")
	values = definition.as_payload()
	db.sql(f"INSERT INTO stockguidance_zscore_series (series_key,{','.join('`'+c+'`' for c in values)},created_at) VALUES ({','.join('?' for _ in range(len(values)+2))})",(definition.series_key,*values.values(),"2026-01-01"))
	def context(calendar,requested,max_window):
		assert max_window==20
		raise RuntimeError("context checked before any write")
	monkeypatch.setattr(module,"_session_context",context)
	with pytest.raises(RuntimeError,match="context checked"):
		module.run_simplified_update(source,db,calendar,(sessions[-1],),provider=None,clock=object())
	assert all(sql.lstrip().split()[0] in {"SELECT","START"} for sql,_ in db.statements)


def test_sparse_history_union_presence_and_missing_targets(prepared_store):
	from stockguidance.config.history import HistoryLoadOptions
	from stockguidance.features.specification import MissingHistoryPolicy
	from stockguidance.training.configuration import LossSpec, LossObjective
	from stockguidance.training.losses import loss_batch
	from stockguidance.training.service import train_model
	from stockguidance.training.configuration import TrainingConfig, DeviceChoice
	import torch
	source, db, calendar, sessions, decisions, features = prepared_store
	# T29 appears only in the middle, so endpoint selection would exclude it.
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=29 AND date_id<>?", (sessions[3].sequence,))
	# A whole day is absent, with its calendar position retained.
	db.sql("DELETE FROM raw_stock_data WHERE date_id=?", (sessions[4].sequence,))
	db.sql("DELETE FROM transaction_dates WHERE id=?", (sessions[4].sequence,))
	features = FeatureSpecV2(features.ticker_ids, 2, ("relative_close", "present"), missing_history=MissingHistoryPolicy.ZERO_FILL, adjustment=features.adjustment)
	h = load_prepared_history(source, db, calendar, decisions, features, TargetSpec(), options=HistoryLoadOptions(all_tickers=True))
	assert h.features.ticker_ids == (3,17,29)
	x = h.feature_array(decisions[2]).reshape(2,3,2)
	assert (x[1] == 0).all()
	assert (x[0,:,1] == 1).all()
	assert np.isnan(h.target_arrays(decisions[0])[1]).all()
	dataset = h.dataset(decisions, sessions[-1].closes_at)
	assert len(dataset.eligible) == 1
	assert len(dataset.excluded) == 2
	fitted = fit_training_preprocessing(dataset, PreprocessingSpec("standard", "standard"))
	x,y = dataset.with_preprocessing(fitted).case_arrays(0)
	assert np.isfinite(x).all() and np.isnan(y[2])
	assert (x.reshape(2,3,2)[1] == 0).all()
	for objective in LossObjective:
		outputs = torch.tensor([[.3,.1,.9]], requires_grad=True)
		batch = loss_batch(outputs, torch.tensor([[.2,.4,float("nan")]]), LossSpec(objective=objective, version="loss-v2"))
		batch.loss.backward()
		assert batch.value_count == 2
		assert outputs.grad[0,2] == 0
	result = train_model(dataset.with_preprocessing(fitted), TrainingConfig(epochs=1, device=DeviceChoice.CPU), source.data_root / "sparse.sgmodel")
	assert result.artifact is not None


@pytest.mark.parametrize("simulate_every", [None, 1])
def test_sparse_sweep_excludes_unavailable_tickers_without_skipping_decisions(prepared_store, tmp_path, monkeypatch, fitted_models, simulate_every):
	import json
	from stockguidance.database.table_names import load_table_names
	from stockguidance.workflows import flexible_recommendation, flexible_simulation, simulation_runtime
	from stockguidance.workflows.flexible_simulation import SimulationSetup
	from stockguidance.workflows.simulation_sweep import SweepOptions, run_sweep
	source, db, calendar, sessions, decisions, features = prepared_store
	source.database_config.write_text(json.dumps({"host":"fixture", "database":"fixture", "user":"fixture", "password":""}))
	for module in (flexible_recommendation, flexible_simulation, simulation_runtime):
		monkeypatch.setattr(module, "source_from_database", lambda *args: (source, load_table_names()))
		monkeypatch.setattr(module, "MySQLConnectionFactory", lambda: db)
	# Keep these tickers in the trained universe, but make them unavailable to trade.
	for session in sessions[3:]:
		db.sql("DELETE FROM raw_stock_data WHERE ticker_id=29 AND date_id=?", (session.sequence,))
		db.sql("UPDATE raw_stock_data SET transactions=NULL WHERE ticker_id=17 AND date_id=?", (session.sequence,))
	config = tmp_path / "sparse.json"
	config.write_text(json.dumps({"features":{"lookback_sessions":1,"channels":["relative_close","present"],"missing_history":"zero_fill"}, "data_loading":{"all_tickers":True}, "training":{"epochs":1,"device":"cpu"}}))
	db.statements.clear()
	plan = run_sweep(SweepOptions(tmp_path / "dates.json", ("3d",), hidden_layers=((2,),), ensemble_size=2,
		simulation=SimulationSetup(config=config, simulation_period=5, top_k=1, allocation_policy="staggered_halves", epochs=2, simulate_every=simulate_every),
		date_start="2024-07-05", date_end="2024-07-05", datetrials=1, output_directory=tmp_path / "sweep"))
	assert plan["complete"]
	# Ensemble members and their epoch checkpoints must share one bulk load.
	assert len([sql for sql, _ in db.statements if sql.startswith("SELECT date_id,ticker_id,close,")]) == 1
	assert len({id(model.model) for model in fitted_models.values()}) == 2
	pattern = "*/trial1/reports/simulation.json" if simulate_every is None else "*/trial1/epoch-2/reports/simulation.json"
	path, = (tmp_path / "sweep").glob(pattern)
	report = json.loads(path.read_text())
	assert report["successful"] and report["complete"]
	assert report["features"]["ticker_ids"] == [3,17,29]
	assert not any(e["kind"] == "skipped_decision" for e in report["events"])
	assert len(report["decisions"]) > 0
	assert all([item["ticker_id"] for item in decision["ranking"]] == [3] for decision in report["decisions"])


@pytest.mark.parametrize("batch_size", [1, 1000])
def test_sparse_coverage_from_load_matches_aggregate_reference(prepared_store, monkeypatch, batch_size):
	from decimal import Decimal
	from stockguidance.database.prepared_history import Timings
	from stockguidance.features.specification import MissingHistoryPolicy
	from stockguidance.universe.selection import AverageVolumeFilter, UniverseFilters

	source, db, calendar, sessions, decisions, features = prepared_store
	table = seed_zscores(prepared_store)
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=29 AND date_id=?", (sessions[2].sequence,))
	db.sql(f"UPDATE {table} SET status=2,zscore=NULL WHERE ticker_id=17 AND date_id=?", (sessions[2].sequence,))
	features = FeatureSpecV2(features.ticker_ids, 2, (PriceZScore(2), "raw_volume", "present"), missing_history=MissingHistoryPolicy.ZERO_FILL, adjustment=features.adjustment)
	# This filter keeps everyone and exercises the original aggregate path.
	reference = load_prepared_history(source, db, calendar, decisions, features, TargetSpec(),
		filters=UniverseFilters(average_volume=AverageVolumeFilter(1, lower=Decimal(0))))
	original_rows = Timings.rows
	def reversed_load(self, cursor, sql, parameters, name, fetch_size):
		result = original_rows(self, cursor, sql, parameters, name, fetch_size)
		yield from reversed(list(result)) if "load batch" in name else result
	monkeypatch.setattr(Timings, "rows", reversed_load)
	db.statements.clear()
	actual = load_prepared_history(source, db, calendar, decisions, features, TargetSpec(), batch_size=batch_size)
	assert actual.selection == reference.selection
	assert actual.revision == reference.revision
	assert actual.selection["coverage_gaps"] == {"close": [29], "price_zscore_2": [17], "raw_volume": [29]}
	for key in actual.fields:
		np.testing.assert_array_equal(actual.fields[key], reference.fields[key])
	assert not any("GROUP BY ticker_id" in sql for sql, _ in db.statements)
	assert not any("ORDER BY" in sql for sql, _ in db.statements if sql.startswith("SELECT date_id,ticker_id,"))


@pytest.mark.parametrize("sparse", [False, True])
def test_range_coverage_and_load_exclude_unrequested_ids_in_gaps(prepared_store, sparse):
	import sqlite3
	from stockguidance.features.specification import MissingHistoryPolicy

	source, db, calendar, sessions, decisions, features = prepared_store
	table = seed_zscores(prepared_store)
	features = FeatureSpecV2(features.ticker_ids, 2, (PriceZScore(2), "raw_volume"),
		missing_history=MissingHistoryPolicy.ZERO_FILL if sparse else MissingHistoryPolicy.UNAVAILABLE,
		adjustment=features.adjustment)
	reference = load_prepared_history(source, db, calendar, decisions, features, TargetSpec())
	# Keep dates unchanged while moving every database key to an even number.
	with sqlite3.connect(db.path) as connection:
		for name, column in (("transaction_dates", "id"), ("raw_stock_data", "date_id"),
			(table, "date_id"), ("stockguidance_zscore_sessions", "date_id")):
			connection.execute(f"UPDATE {name} SET {column}=-{column}")
			connection.execute(f"UPDATE {name} SET {column}=-2*{column}")
		gap = 2*sessions[3].sequence+1
		connection.execute("INSERT INTO transaction_dates (id,transaction_date,raw_complete,raw_revision) VALUES (?,'2030-01-02',1,?)", (gap, "b"*64))
		for ticker in features.ticker_ids:
			connection.execute("INSERT INTO raw_stock_data (ticker_id,date_id,close,volume,state_id) VALUES (?,?,999,999,1)", (ticker, gap))
			connection.execute(f"INSERT INTO {table} (date_id,ticker_id,zscore,status,quality_flags,gap_length,provenance) VALUES (?,?,999,0,0,0,'[]')", (gap, ticker))
	db.statements.clear()
	actual = load_prepared_history(source, db, calendar, decisions, features, TargetSpec(), batch_size=1)
	assert actual.selection == reference.selection
	assert actual.revision == reference.revision
	for key in actual.fields:
		np.testing.assert_array_equal(actual.fields[key], reference.fields[key])
	for sql, _ in db.statements:
		if "GROUP BY ticker_id" in sql or sql.startswith("SELECT date_id,ticker_id,"):
			assert "date_id IN" not in sql


def test_history_cache_is_scoped_and_matches_full_preparation_request(prepared_store):
	from stockguidance.database.prepared_history import reuse_prepared_history
	db = prepared_store[1]
	with reuse_prepared_history():
		first = load(prepared_store)
		db.statements.clear()
		with reuse_prepared_history():
			assert load(prepared_store) is first
		assert not db.statements
		# A new date scope must load its own snapshot and replace the entry.
		changed = load(prepared_store, extra_sessions=prepared_store[3])
		assert changed is not first and db.statements
		db.statements.clear()
		assert load(prepared_store, extra_sessions=prepared_store[3]) is changed
		assert not db.statements
		with pytest.raises(MemoryError):
			load(prepared_store, max_array_bytes=1)
		# A failed preparation must not publish a partial cache entry.
		assert load(prepared_store, extra_sessions=prepared_store[3]) is changed
	db.statements.clear()
	assert load(prepared_store, extra_sessions=prepared_store[3]) is not changed
	assert db.statements


def test_purchase_coverage_is_decision_bounded_and_requires_current_close(prepared_store):
	from types import SimpleNamespace
	from stockguidance.recommendations.eligibility import assess_eligibility, EligibilityPolicy, EligibilityState
	from stockguidance.recommendations.ranking import rank_scores
	from stockguidance.recommendations.result import RankedTicker
	from stockguidance.market_data.availability import AvailabilityPolicy
	from stockguidance.market_data.publication import DailyPublicationPolicy
	history = load(prepared_store)
	fields = {key: value.copy() for key, value in history.fields.items()}
	fields["transactions"] = np.full_like(fields["close"], 100)
	# 17 starts late; 3 has an interior hole; 29 disappears, with stale
	# transaction counts deliberately retained to test the close requirement.
	fields["close"][0, 0] = np.nan
	fields["close"][2, 1] = np.nan
	fields["close"][3:, 2] = np.nan
	history = replace(history, fields=fields)
	def observations(position):
		return history.liquidity(SimpleNamespace(ticker_ids=history.features.ticker_ids, scope=SimpleNamespace(sessions=(history.sessions[position],))))
	early = {item.ticker_id: item for item in observations(1)}
	assert early[3].interior_missing_sessions == 0  # future hole cannot exclude it
	assert early[17].observed_span_sessions == 1  # leading absence is allowed
	later = observations(3)
	by_id = {item.ticker_id: item for item in later}
	assert by_id[3].interior_missing_sessions == 1
	assert by_id[3].observed_span_sessions == 4
	assert by_id[17].interior_missing_sessions == 0
	assert 29 not in by_id
	entry = history.sessions[4]
	timing = DecisionTiming(history.sessions[3], entry, history.sessions[5], entry.closes_at-timedelta(minutes=30))
	eligibility = assess_eligibility(history.features.ticker_ids, EligibilityPolicy(0), timing, later, AvailabilityPolicy.CURRENT_PREPARED, DailyPublicationPolicy(timedelta(0), "fixture"))
	assert [item.state for item in eligibility] == [EligibilityState.ELIGIBLE, EligibilityState.INELIGIBLE, EligibilityState.UNAVAILABLE]
	scores = tuple(RankedTicker(t, float(score)) for t,score in zip(history.features.ticker_ids, (1,100,1000)))
	assert [item.ticker_id for item in rank_scores(scores, eligibility, 3, allow_unavailable=True)] == [17]


def test_sql_purchase_coverage_counts_only_past_interior_sessions(prepared_store, monkeypatch):
	# This fixture tests coverage SQL; raw-version validation is tested separately.
	monkeypatch.setattr("stockguidance.database.validation_gate.require_raw_pass", lambda *args: None)
	from stockguidance.workflows.simplified_readiness import SimplifiedCloseRepository, SimplifiedEligibilityRepository
	from stockguidance.database.repositories.closes import CloseQuery
	from stockguidance.database.repositories.sessions import SessionQuery
	from stockguidance.market_data.history import HistoryBoundary, HistoryProvenance
	source, db, calendar, sessions, decisions, features = prepared_store
	# Leading/trailing absence is permitted; a later observation reveals an interior gap.
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=17 AND date_id=?", (sessions[0].sequence,))
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=3 AND date_id=?", (sessions[3].sequence,))
	db.sql("DELETE FROM raw_stock_data WHERE ticker_id=29 AND date_id>=?", (sessions[4].sequence,))
	repository = SimplifiedEligibilityRepository(SimplifiedCloseRepository(source, db))
	def read(position):
		cutoff = sessions[position+1].opens_at
		boundary = HistoryBoundary(source.identity, calendar.calendar_id, sessions[0].session_date, HistoryProvenance.EXPLICIT_BOUNDARY, "fixture", cutoff)
		query = CloseQuery(SessionQuery(boundary, (sessions[position],), cutoff), features.ticker_ids)
		return {item.ticker_id: item for item in repository.read(query)}
	assert read(2)[3].interior_missing_sessions == 0
	later = read(4)
	assert later[3].interior_missing_sessions == 1
	assert later[3].observed_span_sessions == 5
	assert later[17].interior_missing_sessions == 0
	assert later[17].observed_span_sessions == 4
	assert 29 not in later


def test_prepared_execution_preserves_zero_transaction_evidence(prepared_store):
	from stockguidance.simulation.prices import RepositoryExecutionPrices
	from stockguidance.market_data.history import HistoryBoundary, HistoryProvenance
	source, db, calendar, sessions, decisions, features = prepared_store
	db.sql("UPDATE raw_stock_data SET transactions=0 WHERE ticker_id=3 AND date_id=?", (sessions[4].sequence,))
	history = load(prepared_store, transaction_sessions=tuple(sessions[1:7]))
	cutoff = sessions[-1].closes_at
	boundary = HistoryBoundary(source.identity, calendar.calendar_id, history.sessions[0].session_date, HistoryProvenance.EXPLICIT_BOUNDARY, "fixture", cutoff)
	frame = RepositoryExecutionPrices(boundary, history, cutoff).read(sessions[4], features.ticker_ids)
	assert dict(frame.transaction_counts) == {17: 37, 3: 0, 29: 49}
	assert {quote.ticker_id for quote in frame.quotes} == {17, 3, 29}
