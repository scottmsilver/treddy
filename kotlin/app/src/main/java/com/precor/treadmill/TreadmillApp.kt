package com.precor.treadmill

import android.app.Application
import com.precor.treadmill.data.sync.SyncEngine
import com.precor.treadmill.di.appModule
import com.precor.treadmill.di.gattPortModule
import org.koin.android.ext.koin.androidContext
import org.koin.core.context.startKoin

class TreadmillApp : Application() {
    override fun onCreate() {
        super.onCreate()
        val koin = startKoin {
            androidContext(this@TreadmillApp)
            modules(appModule, gattPortModule)
        }.koin
        koin.get<SyncEngine>().start()
    }
}
