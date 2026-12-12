#include "columnshard_impl.h"

#include "defs.h"
#include "engines/column_engine_logs.h"
#include "engines/db_wrapper.h"

#include <ydb/library/actors/struct_log/log_stack.h>

#include <util/string/builder.h>

namespace NKikimr::NColumnShard {

// Abort execution needs the tablet's snapshot ordering.
void TWriteOperation::AbortOnExecute(TColumnShard& owner, NTabletFlatExecutor::TTransactionContext& txc) const {
    Y_ABORT_UNLESS(Status != EOperationStatus::Draft);
    StopWriting(TStringBuilder{} << "Transaction was aborted for column shard" << owner.TabletID() << " and lock id " << LockId);
    TBlobGroupSelector dsGroupSelector(owner.Info());
    NOlap::TDbWrapper dbTable(txc.DB, &dsGroupSelector);

    const auto abortSnapshot = owner.SnapshotOrdering.GetSnapshotForWriteAbort(owner.GetProgressTxController());
    for (auto&& i : InsertWriteIds) {
        owner.MutableIndexAs<NOlap::TColumnEngineForLogs>().MutableGranuleVerified(PathId.InternalPathId).AbortPortionOnExecute(txc, i,
            abortSnapshot);
    }
}

void TOperationsManager::AbortTransactionOnExecute(
    TColumnShard& owner, const ui64 txId, const ui64 lockId, NTabletFlatExecutor::TTransactionContext& txc) {
    YDB_LOG_CREATE_CONTEXT_COMP(NKikimrServices::TX_COLUMNSHARD_TX,
        {"txId", txId},
        {"lockId", lockId});

    auto& lock = GetLockVerified(lockId);
    lock.SetAborted(txId);

    TVector<TWriteOperation::TPtr> aborted;
    for (auto&& opPtr : lock.GetWriteOperations()) {
        opPtr->AbortOnExecute(owner, txc);
        aborted.emplace_back(opPtr);
    }

    OnTransactionFinishOnExecute(aborted, lock, txId, txc);
}

class TAbortWriteTransaction: public NTabletFlatExecutor::TTransactionBase<TColumnShard> {
private:
    using TBase = NTabletFlatExecutor::TTransactionBase<TColumnShard>;

public:
    TAbortWriteTransaction(TColumnShard* self, const ui64 lockId)
        : TBase(self)
        , LockId(lockId)
    {
    }

    virtual bool Execute(TTransactionContext& txc, const TActorContext&) override {
        Self->GetOperationsManager().AbortTransactionOnExecute(*Self, 0, LockId, txc);
        return true;
    }

    virtual void Complete(const TActorContext& /*ctx*/) override {
        Self->GetOperationsManager().AbortTransactionOnComplete(*Self, 0, LockId);
    }

    TTxType GetTxType() const override {
        return TXTYPE_ABORT_LOCK;
    }

private:
    ui64 LockId;
};

void TColumnShard::SubscribeLockIfNotAlready(const ui64 lockId, const ui32 lockNodeId) const {
    auto& lock = OperationsManager->GetLockVerified(lockId);
    if (!lock.IsSubscribed()) {
        lock.SetSubscribed();
        Send(NLongTxService::MakeLongTxServiceID(SelfId().NodeId()),
            std::make_unique<NLongTxService::TEvLongTxService::TEvSubscribeLock>(lockId, lockNodeId));
    }
}

void TColumnShard::TransactionToAbort(const ui64 lockId) {
    if (auto lock = OperationsManager->GetLockOptional(lockId)) {
        if (lock->IsTxIdAssigned()) {
            return;
        }
        lock->SetNeedsAborting();
    }
    TWriteGate::TWritesOfLock writes = GetWriteGate().ExtractWritesOfLock(lockId);
    for (const TWriteTask& task : writes.QueuedWrites) {
        AbortWriteTask(task, "transaction is aborted", ActorContext(), NKikimrDataEvents::TEvWriteResult::STATUS_LOCKS_BROKEN);
    }
    for (const NOlap::TEvPassWriteGate::TPtr& ev : writes.WaitingForLoadedPortions) {
        FailStartedWrite(*ev->Get(), NKikimrDataEvents::TEvWriteResult::STATUS_LOCKS_BROKEN, "transaction is aborted", ActorContext());
    }
    MaybeAbortTransaction(lockId);
}

void TColumnShard::AbortNotProposedTransactions() {
    for (const ui64 lockId : OperationsManager->GetLockIdsOfNotProposedTransactions()) {
        YDB_LOG_WARN_COMP(NKikimrServices::TX_COLUMNSHARD_TX, "",
            {"event", "abort_not_proposed_transaction"},
            {"tabletId", TabletID()},
            {"lockId", lockId});
        TransactionToAbort(lockId);
    }
}

void TColumnShard::MaybeAbortTransaction(const ui64 lockId) {
    auto lock = OperationsManager->GetLockOptional(lockId);
    if (!lock || !lock->ReadyForAborting() || lock->IsTxIdAssigned()) {
        return;
    }

    lock->SetAborting();
    Execute(new TAbortWriteTransaction(this, lockId));
}

void TColumnShard::Handle(NLongTxService::TEvLongTxService::TEvLockStatus::TPtr& ev, const TActorContext& /*ctx*/) {
    auto* msg = ev->Get();
    const ui64 lockId = msg->Record.GetLockId();
    switch (msg->Record.GetStatus()) {
        case NKikimrLongTxService::TEvLockStatus::STATUS_NOT_FOUND:
        case NKikimrLongTxService::TEvLockStatus::STATUS_UNAVAILABLE: {
            TransactionToAbort(lockId);
            break;
        }
        default:
            break;
    }
}

}   // namespace NKikimr::NColumnShard
