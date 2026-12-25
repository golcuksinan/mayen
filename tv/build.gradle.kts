// Android TV istemcisi (§7, §13): WebView'suz saf Android View + VoiceInteractionService.
// Çekirdeğin adresi uygulama içinde saklanır (`Config.kt`); `local.properties` içindeki
// `mayen.url` ve `mayen.appId` geliştirici için isteğe bağlı başlangıç değerleridir.
import java.util.Properties

plugins {
    id("com.android.application") version "9.4.1"
}

val local = Properties().apply {
    rootProject.file("local.properties").takeIf { it.exists() }?.reader()?.use(::load)
}
val coreUrl: String = local.getProperty("mayen.url")?.trim().orEmpty()
val appId: String = local.getProperty("mayen.appId")?.trim().orEmpty().ifEmpty { "com.mayen" }

android {
    namespace = "com.mayen"
    compileSdk {
        version = release(37) { minorApiLevel = 2 }
    }

    defaultConfig {
        applicationId = appId
        minSdk = 31
        targetSdk = 36
        versionCode = 1
        versionName = "0.1"
        buildConfigField("String", "CORE_URL", "\"$coreUrl\"")
    }

    buildFeatures {
        buildConfig = true
    }
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:5.5.0")
}
