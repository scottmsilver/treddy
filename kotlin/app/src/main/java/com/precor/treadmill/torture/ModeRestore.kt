package com.precor.treadmill.torture

/** Where the owner's transport mode is kept while a run changes it. */
interface ModeStore {
    suspend fun mode(): String
    suspend fun setMode(mode: String)
    suspend fun saved(): String?
    suspend fun setSaved(mode: String?)
}

/** Saves the owner's mode before a run and puts it back after, even if the app died in between. */
class ModeRestore(private val store: ModeStore) {
    /** Remembers the current mode, unless a run that never finished already saved one. */
    suspend fun save() {
        if (store.saved() == null) store.setSaved(store.mode())
    }

    /** Puts back the saved mode, if any, and forgets it. Returns the mode restored. */
    suspend fun restoreIfPending(): String? {
        val mode = store.saved() ?: return null
        store.setMode(mode)
        store.setSaved(null)
        return mode
    }
}
